"""Offline checks that the workbook and report survive hostile answer text and show source gaps.

Mock HTTP and a fictional parser only: no network, no real papers.
"""
import hashlib
import json
import shutil

from openpyxl import Workbook, load_workbook
import pytest

from review_pipeline import answers, batch, config, delivery, pdf_parse, provider, route
from batch_fixtures import (DUMMY_JEV_KEY, DUMMY_KEY, MockProvider, default_fields, make_document,
                            write_pdfs, write_review)

KEYS = {"extraction": DUMMY_KEY, "jev": DUMMY_JEV_KEY}
LONG = "word " * 8000                     # 40,000 characters, past Excel's cell limit
BIG = 12345678901234567                    # 17 digits, past what an Excel number keeps


def _figure_block(seed, index, page, *, pixels):
    anchor = "source-" + hashlib.sha256(f"{seed}-fig-{index}".encode()).hexdigest()[:20]
    if pixels:
        path = f"figures/picture-{index}-p{page}.png"
        body = pdf_parse.figure_link(page, path) + f"\nFigure {index}. Fictional reading scores."
        figure = {"path": path, "sha256": "0" * 64, "bytes": 68, "width": 1, "height": 1,
                  "data_url": "data:image/png;base64,iVBORw0KGgo="}
    else:
        body, figure = f"[Figure on PDF page {page}; pixels unavailable]\nFigure {index}. Fictional chart.", None
    text = f'<a id="{anchor}"></a>\n\n{body}'
    return {"id": f"block-{index + 1:03d}", "index": index, "anchor": anchor, "kind": "picture", "text": text,
            "page": page, "pages": [page, page + 1] if index == 8 else [page], "level": None,
            "heading_ids": [], "heading_instance": None, "section": "Results", "bibliography": False,
            "method_section": False, "source_links": [], "figure": figure, "bytes": len(text.encode()),
            "sha256": hashlib.sha256(text.encode()).hexdigest()}


def partial_parse(path):
    """A fictional partly parsed paper: page 3 lost, two figures with pixels and one without."""
    seed = path.read_bytes().decode("latin-1").strip()
    document = make_document(seed)
    document["blocks"] += [_figure_block(seed, 6, 2, pixels=True), _figure_block(seed, 7, 2, pixels=False),
                           _figure_block(seed, 8, 4, pixels=True)]
    document.update(page_count=4, missing_pages=[3],
                    parser={"name": "fake", "status": "partial_success"},
                    warnings=["Docling read this paper only in part; some content may be missing.",
                              "The parser could not read PDF page 3; its text, tables and figures are missing."])
    return document


def hostile_fields(body):
    fields = default_fields(body)
    text = "".join(part.get("text", "") for part in body["input"][1]["content"])
    if "setting" in fields and "=alpha" in text:
        fields["setting"].update(value="=HYPERLINK(\"http://x.test\")\x07 bell", note="@SUM(A1)\x0b")
        fields["enrollment"].update(value=BIG, basis="#N/A")
    elif "setting" in fields:
        fields["setting"].update(value="  \n\t ")           # reported but blank
        fields["enrollment"].update(value=96)
    elif "=alpha" in text:
        fields["retention_assessed"].update(note=LONG)
    return fields


@pytest.fixture
def hostile_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(route, "MAX_REQUEST_FIGURES", 1)
    review_dir = write_review(tmp_path / "review", workers=1)
    batch_dir = batch.prepare(config.load_review(review_dir), pdf_dir=write_pdfs(tmp_path / "pdfs", ("=alpha", "beta")),
                              root=tmp_path / "runs", review_dir=review_dir, parse=partial_parse, out=lambda *_: None)
    mock = MockProvider()
    mock.fields = hostile_fields
    batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS,
                  cache_dir=tmp_path / "runs" / "cache", sleep=lambda s: None, out=lambda *_: None)
    return batch_dir, mock


def _cells(book):
    return [cell for sheet in book.worksheets for row in sheet.iter_rows() for cell in row]


def _rows(sheet):
    return list(sheet.iter_rows(min_row=2, values_only=True))


def test_hostile_text_exports_as_literal_safe_cells_and_keeps_the_raw_answer(hostile_batch):
    batch_dir, mock = hostile_batch
    book = load_workbook(delivery.write_workbook(batch_dir))       # reopened from disk
    assert not [c.coordinate for c in _cells(book) if c.data_type in ("f", "e")]
    results = book["Results"]
    alpha, beta = list(results.iter_rows(min_row=3))
    assert alpha[0].value == "=alpha.pdf" and alpha[0].data_type == "s"
    assert alpha[1].value == '=HYPERLINK("http://x.test")� bell' and alpha[1].data_type == "s"
    assert "replaced" in alpha[1].comment.text
    assert alpha[2].value == str(BIG) and "digits" in alpha[2].comment.text
    assert beta[2].value == 96 and beta[2].data_type == "n"                # a sibling of the blank stays
    assert beta[1].value is None and "blank" in beta[1].comment.text
    evidence = {(r[0], r[2]): r for r in _rows(book["Evidence"])}
    assert evidence[("=alpha.pdf", "Enrollment")][5] == "#N/A"
    assert evidence[("=alpha.pdf", "Setting")][7] == "@SUM(A1)�"
    assert evidence[("beta.pdf", "Setting")][4] == "unreadable"
    assert "blank_value" in evidence[("beta.pdf", "Setting")][8]
    note = evidence[("=alpha.pdf", "Retention assessed?")][7]
    assert len(note) == delivery.MAX_CELL_CHARS and note.endswith(delivery.CUT_MARKER)
    # The saved answers keep exactly what the model sent.
    saved = json.loads((batch_dir / "papers" / "p001" / "study_design" / "answer.json").read_text())
    assert saved["fields"]["setting"]["value"].endswith("\x07 bell")
    assert saved["fields"]["enrollment"]["value"] == BIG
    blank = json.loads((batch_dir / "papers" / "p002" / "study_design" / "answer.json").read_text())
    assert blank["fields"]["setting"]["flags"][0] == "blank_value"
    assert blank["fields"]["setting"]["raw_value"] == "  \n\t "
    assert blank["fields"]["enrollment"]["readable"] and blank["state"] == "partial"


def test_source_gaps_and_figures_show_in_status_and_report(hostile_batch):
    batch_dir, mock = hostile_batch
    sent = [part["type"] for call in mock.calls("extract") for part in call["body"]["input"][1]["content"]]
    assert sent.count("input_image") == len(mock.calls("extract"))  # one image per request, the limit here
    book = load_workbook(delivery.write_workbook(batch_dir))
    status = _rows(book["Run status"])
    assert [c.value for c in book["Run status"][1]][-2:] == ["Source warnings", "Figures"]
    row = next(r for r in status if r[0] == "beta.pdf")
    assert "Parsed only in part (parser status partial_success)" in row[8]
    assert "Missing PDF pages: 3." in row[8]
    assert "1 figure image(s) sent" in row[9]
    assert "not sent as images" in row[9] and "PDF pages 4, 5" in row[9]
    assert "Figure on PDF page 2 had no image (pixels unavailable)" in row[9]
    assert "Missing PDF pages" in book["Results"]["A4"].comment.text
    value = delivery.report(batch_dir)
    assert {s["paper"] for s in value["source_warnings"]} == {"=alpha.pdf", "beta.pdf"}
    assert value["source_warnings"][0]["missing_pages"] == [3]
    assert all(f["omitted"] == 1 and f["omitted_pages"] == [4, 5] for f in value["figures"])
    text = delivery.format_report(value)
    assert "Source beta.pdf: Parsed only in part" in text and "Check them in the PDF" in text


def test_moved_hostile_batch_re_exports_the_same_cells(hostile_batch, tmp_path):
    batch_dir, _ = hostile_batch
    first = load_workbook(delivery.write_workbook(batch_dir))
    moved = tmp_path / "elsewhere" / "batch"
    shutil.move(str(batch_dir), moved)
    for gone in ("pdfs", "review", "runs"):
        shutil.rmtree(tmp_path / gone, ignore_errors=True)
    again = load_workbook(delivery.write_workbook(moved, tmp_path / "again.xlsx"))
    for name in ("Results", "Evidence", "Run status"):
        assert ([[c.value for c in r] for r in again[name].iter_rows()]
                == [[c.value for c in r] for r in first[name].iter_rows()])
    assert delivery.report(moved)["source_warnings"]


@pytest.mark.parametrize("value, shown, data_type, changed", [
    ("=1+1", "=1+1", "s", False),
    ("+44 20", "+44 20", "s", False),
    ("#DIV/0!", "#DIV/0!", "s", False),
    ("plain", "plain", "s", False),
    ("a\x00b\x1fc", "a�b�c", "s", True),
    ("lone \ud800 surrogate", "lone � surrogate", "s", True),
    ("tab\tand\nnewline", "tab\tand\nnewline", "s", False),
    (0, 0, "n", False),
    (2.5, 2.5, "n", False),
    (10 ** 15 - 1, 10 ** 15 - 1, "n", False),
    (-(10 ** 15), str(-(10 ** 15)), "s", True),
    (True, "Yes", "s", False),
    (None, None, "n", False),
])
def test_put_writes_data_never_formulas(tmp_path, value, shown, data_type, changed):
    book = Workbook()
    cell = book.active["A1"]
    notes = delivery._put(cell, value)
    assert bool(notes) is changed
    path = tmp_path / "one.xlsx"
    book.save(path)
    again = load_workbook(path).active["A1"]
    assert again.value == shown and again.data_type == data_type


def test_long_text_is_cut_visibly_not_silently():
    text, notes = delivery.safe_text("x" * 40000)
    assert len(text) == delivery.MAX_CELL_CHARS and text.endswith(delivery.CUT_MARKER) and notes
    assert delivery.safe_text("x" * delivery.MAX_CELL_CHARS) == ("x" * delivery.MAX_CELL_CHARS, [])


def test_reported_blank_text_is_unreadable_and_siblings_survive():
    section = {"fields": [{"key": "where", "type": "text"}, {"key": "n", "type": "number"}]}
    record = answers.read_field(section["fields"][0], {"value": " 　 ", "status": "reported", "anchors": ["a"]},
                                {"a"})
    assert not record["readable"] and record["flags"] == ["blank_value"] and record["raw_value"] == " 　 "
    assert answers.cell_value(record) is None
    assert answers.read_field(section["fields"][1], {"value": 3, "status": "reported", "anchors": ["a"]},
                              {"a"})["readable"]


def test_report_text_hides_terminal_control_characters():
    value = {"batch": "b", "batch_id": "x", "mode": "whole", "model": "m\x1b[31m", "papers": 1, "skipped": [
        {"name": "evil\x1b]0;title\x07.pdf", "reason": "not a PDF"}], "sections": {}, "calls": {
        "extraction": 0, "jev": 0, "jev_reused": 0}, "cost": {"priced_calls": 0, "unpriced_calls": 0,
        "possibly_charged_calls": 0, "bases": [], "known_usd": 0}, "elapsed_s": 0, "unfinished_sessions": 0,
        "share_sent": {}, "source_warnings": [], "figures": []}
    assert "\x1b" not in delivery.format_report(value) and "\x07" not in delivery.format_report(value)
