"""Offline delivery from a saved batch: the workbook and the report. No calls, no review folder.

Everything is read from the batch folder alone, so a moved batch, with its PDFs,
review folder and cache gone, still exports the same cells and the same report.

The saved answers stay exactly as received. Only the copy written to a cell is
made safe: every text cell on every sheet is stored as literal text (never a
formula or an Excel error, whatever it starts with), characters a workbook cannot
hold are replaced with U+FFFD, text past Excel's cell limit is cut with a marker,
and an integer with more digits than Excel keeps is shown as text. Each such change
gets a comment on its cell; on Results the cell is also shaded.
"""
import math
import os
from pathlib import Path
import re
import tempfile

from openpyxl import Workbook
from openpyxl.cell.cell import ERROR_CODES, ILLEGAL_CHARACTERS_RE
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import answers, batch, provider, route

NO_ANSWER_FILL = PatternFill("solid", start_color="FFD9D9D9", end_color="FFD9D9D9")
FLAG_FILL = PatternFill("solid", start_color="FFFFF2CC", end_color="FFFFF2CC")
FLAG_TEXT = {
    "bad_citation": "Cites a passage that was not sent; check the source.",
    "uncited": "No passage cited.",
    "over_word_limit": "Longer than the field's word limit.",
    "value_with_missing_marker": "A value came with an N/R or N/A status; the marker is shown.",
    "malformed_basis": "The basis could not be read.",
    "malformed_note": "The note could not be read.",
    "malformed_anchors": "The citations could not be read.",
}
UNREADABLE_TEXT = {"missing": "The answer for this field is missing.",
                   "malformed": "The answer for this field could not be read.",
                   "unknown_status": "The answer's status could not be read.",
                   "reported_without_value": "Marked reported but no value was given.",
                   "wrong_type": "The value has the wrong type for this column.",
                   "blank_value": "Marked reported but the text was blank."}
MAX_CELL_CHARS = 32767            # Excel's limit for one cell, and for one comment
EXCEL_DIGITS = 15                 # significant digits an Excel number keeps
CUT_MARKER = " [... cut: Excel cell limit]"
_UNSTORABLE = re.compile(ILLEGAL_CHARACTERS_RE.pattern + "|[\ud800-\udfff\ufffe\uffff]")
_TERMINAL_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
_LITERAL_PREFIX = ("=", "+", "-", "@")
_NO_PIXELS = re.compile(r"\[Figure on PDF page (\d+); ([^\]]+)\]")


# ---------------------------------------------------------------- safe cells

def safe_text(value, limit=MAX_CELL_CHARS):
    """``(text, notes)``: text a workbook can store, and a note for each change made to it."""
    text = str(value)
    notes = []
    cleaned = _UNSTORABLE.sub("\ufffd", text)
    if cleaned != text:
        notes.append("Characters a workbook cannot store were replaced with \ufffd; "
                     "the batch folder keeps the original.")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - len(CUT_MARKER)] + CUT_MARKER
        notes.append(f"Longer than Excel's {limit:,}-character cell limit and cut short; "
                     "the batch folder keeps the full text.")
    return cleaned, notes


def _put(cell, value):
    """Write one value as data, never as a formula; returns notes on any change made."""
    notes = []
    if isinstance(value, bool):
        value = "Yes" if value else "No"
    if isinstance(value, int) and len(str(abs(value))) > EXCEL_DIGITS:
        value = str(value)
        notes.append(f"Has more than {EXCEL_DIGITS} digits, more than an Excel number keeps; "
                     "shown as text so no digit is lost.")
    elif isinstance(value, float) and not math.isfinite(value):
        value = str(value)
        notes.append("Not a finite number; shown as text.")
    if value is None or isinstance(value, (int, float)):
        cell.value = value
        return notes
    text, changed = safe_text(value)
    cell.value = text
    cell.data_type = "s"                      # literal text even when it starts with "=" or reads "#N/A"
    if text.startswith(_LITERAL_PREFIX) or text in ERROR_CODES:
        cell.quotePrefix = True               # stays text if a reviewer edits the cell in Excel
    return notes + changed


def _note(cell, *texts):
    """Add text to the cell's comment, keeping what is already there."""
    parts = ([cell.comment.text] if cell.comment else []) + [t for t in texts if t]
    if parts:
        text, _ = safe_text("\n".join(parts))
        cell.comment = Comment(text, "review")


def _write_row(sheet, row, values):
    for column, value in enumerate(values, start=1):
        cell = sheet.cell(row, column)
        _note(cell, *_put(cell, value))


def _plain(value):
    """Text for a terminal line: control characters shown as U+FFFD."""
    return _TERMINAL_CONTROL.sub("\ufffd", str(value))


# ---------------------------------------------------------------- source and figure warnings

def _source(paper, document):
    """Parser status, missing pages and parse warnings for one paper.

    Prefers the batch's paper record; a batch written before those fields existed
    falls back to the paper's saved ``document.json``.
    """
    document = document or {}
    status = paper.get("parser_status", (document.get("parser") or {}).get("status"))
    missing = paper.get("missing_pages", document.get("missing_pages")) or []
    warnings = paper.get("parse_warnings", document.get("warnings")) or []
    missing = sorted({n for n in missing if type(n) is int})
    warnings = [str(w) for w in warnings if str(w).strip()]
    return {"parser_status": status, "partial": status not in (None, "success"),
            "missing_pages": missing, "warnings": warnings}


def _source_text(source):
    parts = []
    if source["partial"]:
        parts.append(f"Parsed only in part (parser status {source['parser_status']}).")
    if source["missing_pages"]:
        parts.append("Missing PDF pages: " + ", ".join(map(str, source["missing_pages"])) + ".")
    parts += source["warnings"]
    return " ".join(parts)


def _pages(block):
    pages = block.get("pages") or ([block["page"]] if block.get("page") is not None else [])
    return [p for p in pages if type(p) is int]


def _page_list(pages):
    pages = sorted(set(pages))
    return ("page " if len(pages) == 1 else "pages ") + ", ".join(map(str, pages))


def _figures(selection, document):
    """What happened to the figures in one section's selected passages, or None.

    Uses the figures the selection recorded as omitted when it has them; otherwise
    recomputes them from the saved selection and document with the same rule the
    request used, so an older batch shows them too.
    """
    if not selection or not document:
        return None
    by_id = {b.get("id"): b for b in document.get("blocks") or [] if isinstance(b, dict)}
    blocks = [by_id[i] for i in selection.get("block_ids") or [] if i in by_id]
    attached, omitted = route.request_figures(blocks)
    left_out = {f.get("path") for f in omitted}
    omitted_pages = [p for b in blocks if (b.get("figure") or {}).get("path") in left_out for p in _pages(b)]
    recorded = selection.get("omitted_figures")
    if isinstance(recorded, list) and all(isinstance(f, dict) for f in recorded):
        omitted = recorded
        omitted_pages = [p for f in recorded for p in _pages(f)]
        attached = [None] * max(0, sum(1 for b in blocks if b.get("figure")) - len(recorded))
    no_pixels = []
    for block in blocks:
        if block.get("figure"):
            continue
        for match in _NO_PIXELS.finditer(block.get("text") or ""):
            no_pixels.append({"page": int(match.group(1)), "why": match.group(2)})
    return {"attached": len(attached), "omitted": len(omitted), "omitted_pages": sorted(set(omitted_pages)),
            "without_pixels": no_pixels}


def _figure_text(figures):
    if not figures:
        return ""
    parts = []
    if figures["attached"]:
        parts.append(f"{figures['attached']} figure image(s) sent.")
    if figures["omitted"]:
        where = (" on PDF " + _page_list(figures["omitted_pages"])) if figures["omitted_pages"] else ""
        parts.append(f"{figures['omitted']} selected figure(s){where} not sent as images (request limit of "
                     f"{route.MAX_REQUEST_FIGURES} images or {route.MAX_REQUEST_FIGURE_BYTES // (1024 * 1024)} MB); "
                     "their captions were sent. Check them in the PDF.")
    for item in figures["without_pixels"]:
        parts.append(f"Figure on PDF page {item['page']} had no image ({item['why']}); only its caption was sent.")
    return " ".join(parts)


def _load(batch_dir):
    record = batch.load_batch(batch_dir)
    rows = []
    for paper in record["papers"]:
        document = batch.read_json(Path(batch_dir) / "papers" / paper["id"] / "document.json")
        source = _source(paper, document)
        sections = {}
        for entry in record["sections"]:
            sdir = batch.section_dir(batch_dir, paper, entry)
            sections[entry["key"]] = {"state": batch.read_json(sdir / "state.json") or {"state": "pending"},
                                      "answer": batch.read_json(sdir / "answer.json"),
                                      "selection": batch.read_json(sdir / "selection.json"),
                                      "attempts": batch.read_json(sdir / "attempts.json", []),
                                      "jev_attempts": batch.read_json(sdir / "jev.attempts.json", []),
                                      "scores": batch.read_json(sdir / "scores.json")}
            sections[entry["key"]]["figures"] = _figures(sections[entry["key"]]["selection"], document)
        rows.append(({**paper, "source": source}, sections))
    return record, rows


def _no_answer_reason(section):
    state = section["state"]
    if state["state"] == "done":
        return None
    if state["state"] == "pending":
        return "Not run yet" + (f" ({state['cause']})" if state.get("cause") else "") + "."
    return f"No answer: {state.get('cause') or state['state']}. See Run status."


def _status_label(state):
    return {"done": "answered", "failed": "failed", "uncertain": "interrupted (may have been charged)",
            "pending": "not run"}.get(state["state"], state["state"])


def _section_cost(section):
    costs = [a.get("cost") for a in section["attempts"] + section["jev_attempts"]
             if a.get("status") in ("received", "uncertain")]
    return provider.summarize_costs(costs)


def _atomic_save(workbook, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".writing-", suffix=".xlsx")
    os.close(fd)
    try:
        workbook.save(temporary)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _field_view(field):
    """The field as the workbook shows it: a reported blank text is unreadable, as the reader now marks it."""
    if (field and field.get("readable") and field.get("status") == "reported"
            and isinstance(field.get("value"), str) and not field["value"].strip()):
        return {**field, "readable": False, "flags": ["blank_value"] + [f for f in field.get("flags") or []
                                                                        if f != "uncited"]}
    return field


def write_workbook(batch_dir, path=None):
    """Write the batch's workbook (default ``results.xlsx`` in the batch) and return its path."""
    batch_dir = Path(batch_dir)
    record, rows = _load(batch_dir)
    columns = record["columns"]
    book = Workbook()
    sheet = book.active
    sheet.title = "Results"
    bold = Font(bold=True)
    for row, text in ((1, "Section"), (2, "Paper")):
        _write_row(sheet, row, [text])
        sheet.cell(row, 1).font = bold
    start = 2
    for index, column in enumerate(columns, start=2):
        cell = sheet.cell(2, index)
        _note(cell, *_put(cell, column["heading"]))
        cell.font = bold
        last = index == len(columns) + 1 or columns[index - 1]["section"] != column["section"]
        if last:
            cell = sheet.cell(1, start)
            _note(cell, *_put(cell, column["section_title"]))
            cell.font = bold
            if index > start:
                sheet.merge_cells(start_row=1, start_column=start, end_row=1, end_column=index)
            start = index + 1
    evidence = book.create_sheet("Evidence")
    _write_row(evidence, 1, ["Paper", "Section", "Field", "Cell", "Status", "Basis", "Passages cited", "Note", "Flags"])
    for cell in evidence[1]:
        cell.font = bold
    evidence_row = 2
    for row_index, (paper, sections) in enumerate(rows, start=3):
        cell = sheet.cell(row_index, 1)
        _note(cell, *_put(cell, paper["name"]))
        source_text = _source_text(paper["source"])
        if source_text:
            cell.fill = FLAG_FILL
            _note(cell, "Source: " + source_text)
        for col_index, column in enumerate(columns, start=2):
            section = sections[column["section"]]
            cell = sheet.cell(row_index, col_index)
            reason = _no_answer_reason(section)
            answer = section["answer"]
            if reason or not answer:
                cell.fill = NO_ANSWER_FILL
                _note(cell, reason or "No answer saved.")
                continue
            field = _field_view(answer["fields"].get(column["field"]))
            value = answers.cell_value(field)
            changed = _put(cell, value)          # numbers stay numeric; Yes/No, N/R and N/A are text
            if field is None or not field.get("readable"):
                flags = (field or {}).get("flags") or ["missing"]
                cell.fill = NO_ANSWER_FILL
                _note(cell, UNREADABLE_TEXT.get(flags[0], "This field could not be read."))
            else:
                notes = [FLAG_TEXT[f] for f in field["flags"] if f in FLAG_TEXT and f != "uncited"]
                if notes:
                    cell.fill = FLAG_FILL
                    extra = f" ({', '.join(field.get('bad_anchors', []))})" if "bad_citation" in field["flags"] else ""
                    _note(cell, " ".join(notes) + extra)
            if changed:
                cell.fill = FLAG_FILL
                _note(cell, *changed)
            readable = bool(field and field.get("readable"))
            _write_row(evidence, evidence_row, [
                paper["name"], column["section_title"], column["heading"], value,
                (field or {}).get("status") if readable else "unreadable", (field or {}).get("basis") or "",
                ", ".join((field or {}).get("anchors") or []), (field or {}).get("note") or "",
                ", ".join((field or {}).get("flags") or [])])
            evidence_row += 1
    sheet.freeze_panes = "B3"
    sheet.column_dimensions["A"].width = 36
    for index in range(2, len(columns) + 2):
        sheet.column_dimensions[get_column_letter(index)].width = 22
    status = book.create_sheet("Run status")
    _write_row(status, 1, ["Paper", "Section", "Status", "Stage", "Cause", "Calls", "Cost (USD)",
                           "Share of paper sent", "Source warnings", "Figures"])
    for cell in status[1]:
        cell.font = bold
    titles = {s["key"]: s.get("title") or s["key"] for s in record["review"]["sections"]}
    status_row = 2
    for paper, sections in rows:
        source_text = _source_text(paper["source"])
        for key, section in sections.items():
            state = section["state"]
            cost = _section_cost(section)
            share = (section["selection"] or {}).get("share")
            calls = len(section["attempts"]) + len(section["jev_attempts"])
            _write_row(status, status_row, [
                paper["name"], titles[key], _status_label(state), state.get("stage") or "",
                state.get("cause") or ("some fields unreadable" if state.get("answer") == "partial" else ""),
                calls, cost["known_usd"] if cost["priced_calls"] else None, share, source_text,
                _figure_text(section["figures"])])
            status_row += 1
    for skipped in record["skipped"]:
        _write_row(status, status_row, [skipped["name"], "", "skipped", "before starting", skipped["reason"],
                                        0, None, None, "", ""])
        status_row += 1
    for column, width in zip("ABCDEFGHIJ", (36, 22, 18, 20, 48, 8, 12, 12, 48, 48)):
        status.column_dimensions[column].width = width
    for sheet_ in (evidence, status):
        for row in sheet_.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(wrap_text=False, vertical="top")
    target = Path(path) if path else batch_dir / "results.xlsx"
    _atomic_save(book, target)
    return target


def report(batch_dir):
    """Status, cost, elapsed time and the share of each paper sent per section, from the batch alone."""
    batch_dir = Path(batch_dir)
    record, rows = _load(batch_dir)
    counts, costs, possibly_charged = {}, [], 0
    shares = {entry["key"]: [] for entry in record["sections"]}
    calls = {"extraction": 0, "jev": 0, "jev_reused": 0}
    sources, figures = [], []
    for paper, sections in rows:
        source = paper["source"]
        if source["partial"] or source["missing_pages"] or source["warnings"]:
            sources.append({"paper": paper["name"], **source})
        for key, section in sections.items():
            seen = section["figures"]
            if seen and (seen["omitted"] or seen["without_pixels"]):
                figures.append({"paper": paper["name"], "section": key, **seen})
            label = _status_label(section["state"])
            counts[label] = counts.get(label, 0) + 1
            for group, items in (("extraction", section["attempts"]), ("jev", section["jev_attempts"])):
                for attempt in items:
                    if attempt.get("status") in ("received", "uncertain"):
                        costs.append(attempt.get("cost"))
                        calls[group] += 1
                    if attempt.get("status") == "uncertain":
                        possibly_charged += 1
            if (section["scores"] or {}).get("source") == "cache":
                calls["jev_reused"] += 1
            share = (section["selection"] or {}).get("share")
            if share is not None:
                shares[key].append(share)
    sessions = [e for e in batch.events(batch_dir) if e.get("event") == "session_end"]
    elapsed = sum(float(e.get("elapsed_s") or 0) for e in sessions)
    unfinished = sum(1 for e in batch.events(batch_dir) if e.get("event") == "session_start") - len(sessions)
    summary = provider.summarize_costs(costs)
    return {"batch": str(batch_dir), "batch_id": record["batch_id"], "created_utc": record["created_utc"],
            "mode": record["review"]["routing"]["mode"], "model": record["review"]["provider"]["model"],
            "papers": len(record["papers"]), "skipped": record["skipped"], "sections": counts,
            "calls": calls, "cost": {**summary, "possibly_charged_calls": possibly_charged},
            "source_warnings": sources, "figures": figures,
            "elapsed_s": round(elapsed, 3), "unfinished_sessions": max(0, unfinished),
            "share_sent": {key: {"papers": len(v), "mean": round(sum(v) / len(v), 4) if v else None,
                                 "min": min(v) if v else None, "max": max(v) if v else None}
                           for key, v in shares.items()}}


def format_report(value):
    cost = value["cost"]
    if cost["priced_calls"] and not cost["unpriced_calls"]:
        money = f"${cost['known_usd']:.4f} ({' and '.join(b.replace('_', ' ') for b in cost['bases'])})"
    elif cost["priced_calls"]:
        money = f"at least ${cost['known_usd']:.4f}; {cost['unpriced_calls']} call(s) unpriced"
    else:
        money = "unpriced" if cost["unpriced_calls"] else "$0 (no calls)"
    lines = [f"Batch {value['batch_id']} ({value['mode']} mode, model {_plain(value['model'])})",
             f"  Folder: {_plain(value['batch'])}",
             f"  Papers: {value['papers']}; skipped inputs: {len(value['skipped'])}",
             "  Sections: " + ", ".join(f"{n} {k}" for k, n in sorted(value["sections"].items())),
             f"  Calls: {value['calls']['extraction']} extraction, {value['calls']['jev']} Jev, "
             f"{value['calls']['jev_reused']} Jev scorings reused",
             f"  Cost: {money}",
             f"  Elapsed: {value['elapsed_s']:.1f} s of calls and processing"
             + (f" (+{value['unfinished_sessions']} session(s) stopped without a record)" if value["unfinished_sessions"] else "")]
    if cost["possibly_charged_calls"]:
        lines.append(f"  Interrupted calls that may have been charged: {cost['possibly_charged_calls']}")
    lines.append("  Share of each paper's text sent, by section (mean, min-max):")
    for key, share in value["share_sent"].items():
        if share["mean"] is None:
            lines.append(f"    {key}: no passages sent yet")
        else:
            lines.append(f"    {key}: {share['mean']:.0%} ({share['min']:.0%}-{share['max']:.0%}, {share['papers']} papers)")
    for item in value.get("source_warnings") or []:
        lines.append(f"  Source {_plain(item['paper'])}: {_plain(_source_text(item))}")
    for item in value.get("figures") or []:
        lines.append(f"  Figures {_plain(item['paper'])} / {_plain(item['section'])}: {_plain(_figure_text(item))}")
    for item in value["skipped"]:
        lines.append(f"  Skipped {_plain(item['name'])}: {_plain(item['reason'])}")
    return "\n".join(lines)
