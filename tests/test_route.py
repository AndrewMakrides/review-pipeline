"""Offline checks for local parsing and evidence routing. Synthetic papers only; no network."""
import copy
import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from review_pipeline import config, pdf_parse, route

pytest.importorskip("docling_core")
pdfium = pytest.importorskip("pypdfium2")

from docling_core.types.doc import (  # noqa: E402
    BoundingBox, CoordOrigin, DocItemLabel, DoclingDocument, ProvenanceItem, Size, TableCell, TableData)

PAGE = (600.0, 800.0)


def _prov(page, top, bottom=None, left=50.0, right=550.0, text=""):
    bottom = top + 20 if bottom is None else bottom
    return ProvenanceItem(page_no=page, charspan=(0, len(text)), bbox=BoundingBox(
        l=left, t=PAGE[1] - top, r=right, b=PAGE[1] - bottom, coord_origin=CoordOrigin.BOTTOMLEFT))


def _cells(rows, header=True):
    cells = []
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            cells.append(TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1,
                                   start_col_offset_idx=c, end_col_offset_idx=c + 1,
                                   column_header=header and r == 0))
    return TableData(num_rows=len(rows), num_cols=len(rows[0]), table_cells=cells)


def synthetic_document():
    """A fictional two-page tutoring paper with a grid table, a spanning table and a figure."""
    doc = DoclingDocument(name="whatever-name")
    for page in (1, 2):
        doc.add_page(page_no=page, size=Size(width=PAGE[0], height=PAGE[1]))
    doc.add_title("Peer tutoring in rural schools", prov=_prov(1, 40))
    doc.add_text(DocItemLabel.TEXT, "Journal of Imaginary Education 12(3)", prov=_prov(1, 70))
    doc.add_heading("Methods", prov=_prov(1, 120))
    doc.add_text(DocItemLabel.TEXT, "We enrolled 120 pupils; P ¼ 0.02 and change \x000.5 points.",
                 prov=_prov(1, 150))
    doc.add_list_item("Pupils aged 8 to 11 [sic] *were* eligible", prov=_prov(1, 180),
                      parent=doc.add_list_group())
    caption = doc.add_text(DocItemLabel.CAPTION, "Table 1. Enrollment by school", prov=_prov(1, 210))
    table = doc.add_table(data=_cells([["School", "Enrolled"], ["North", "60"], ["South", "60"]]),
                          caption=caption, prov=_prov(1, 230, 330))
    note = doc.add_text(DocItemLabel.FOOTNOTE, "Counts at baseline.", prov=_prov(1, 340))
    table.footnotes.append(note.get_ref())
    doc.add_heading("Results", prov=_prov(2, 40))
    doc.add_text(DocItemLabel.TEXT, "Reading scores rose by 4 points.", prov=_prov(2, 70))
    spanning = TableData(num_rows=2, num_cols=2, table_cells=[
        TableCell(text="Outcome", start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0,
                  end_col_offset_idx=2, col_span=2, column_header=True),
        TableCell(text="Reading", start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=0,
                  end_col_offset_idx=1),
        TableCell(text="+4", start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=1,
                  end_col_offset_idx=2)])
    doc.add_table(data=spanning, prov=_prov(2, 100, 200))
    figure_caption = doc.add_text(DocItemLabel.CAPTION, "Figure 1. Score trend", prov=_prov(2, 420))
    doc.add_picture(caption=figure_caption, prov=_prov(2, 220, 400, 100, 300))
    doc.add_heading("References", prov=_prov(2, 500))
    doc.add_text(DocItemLabel.TEXT, "Doe J. A fictional study. 2020.", prov=_prov(2, 530))
    return doc


def blank_pdf(path, pages=2):
    pdf = pdfium.PdfDocument.new()
    for _ in range(pages):
        pdf.new_page(*PAGE)
    pdf.save(str(path))
    pdf.close()
    return path


@pytest.fixture
def document(tmp_path):
    pdf = blank_pdf(tmp_path / "paper.pdf")
    return pdf_parse.document_from_docling(synthetic_document(), pdf, doc_id="d" * 64)


SECTION = {
    "key": "study_design", "title": "Study design",
    "rules": "Record what the paper states.",
    "about": "Passages describing schools and pupils are relevant.",
    "fields": [
        {"key": "setting", "heading": "Setting", "type": "text",
         "about": "Where the study ran.", "rule": "Name the region only."},
        {"key": "enrollment", "heading": "Enrollment", "type": "number",
         "about": "Pupil counts at enrollment, completion or analysis.",
         "rule": "Record the number enrolled before withdrawals."},
    ],
}
JEV = {"mode": "jev", "threshold": 0.5, "first_page": False, "figures": False,
       "fallback_threshold": 0.2, "minimum_bytes": 0}


def by_kind(document, kind):
    return [b for b in document["blocks"] if b["kind"] == kind]


def scores_for(document, high=(), value=0.9):
    return {b["id"]: (value if b["id"] in high else 0.0) for b in document["blocks"]}


# ------------------------------------------------------------------- parsing
def test_document_is_json_safe_with_anchored_blocks(document):
    assert json.loads(json.dumps(document, allow_nan=False)) == document
    assert document["format"] == pdf_parse.FORMAT and document["page_count"] == 2
    for i, block in enumerate(document["blocks"]):
        assert block["index"] == i
        assert block["text"].startswith(f'<a id="{block["anchor"]}"></a>\n\n')
        assert block["id"] == f"block-{i + 1:03d}"
    assert len({b["anchor"] for b in document["blocks"]}) == len(document["blocks"])


def test_ids_do_not_depend_on_pdf_name_or_folder(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = blank_pdf(tmp_path / "a" / "x.pdf")
    second = tmp_path / "b" / "completely different.pdf"
    shutil.copy(first, second)
    one = pdf_parse.document_from_docling(synthetic_document(), first, doc_id="d" * 64)
    two = pdf_parse.document_from_docling(synthetic_document(), second, doc_id="d" * 64)
    assert one == two
    assert "x.pdf" not in json.dumps(one) and "completely different" not in json.dumps(two)


def test_headings_sections_and_flags(document):
    blocks = document["blocks"]
    title, methods = blocks[0], next(b for b in blocks if b["text"].endswith("## Methods"))
    assert title["text"].endswith("# Peer tutoring in rural schools") and title["level"] == 1
    enrolled = next(b for b in blocks if "120 pupils" in b["text"])
    assert enrolled["heading_ids"] == [title["id"], methods["id"]]
    assert enrolled["method_section"] and enrolled["section"] == "Methods"
    reference = next(b for b in blocks if "fictional study" in b["text"])
    assert reference["bibliography"] and not enrolled["bibliography"]


def test_text_is_escaped_and_glyphs_repaired(document):
    enrolled = next(b for b in document["blocks"] if "120 pupils" in b["text"])
    assert "P = 0.02" in enrolled["text"] and "−0.5" in enrolled["text"]
    assert document["glyph_repair"]["equals_repaired"] == 1
    assert document["glyph_repair"]["minus_repaired"] == 1
    item = next(b for b in document["blocks"] if b["kind"] == "list_item")
    assert "\\[sic\\] \\*were\\*" in item["text"] and item["text"].split("\n\n")[1].startswith("- ")


def test_grid_table_keeps_its_linked_caption_and_footnote(document):
    grid, spanning = by_kind(document, "table")
    assert grid["table"] and grid["table_format"] == "markdown"
    assert "**Table 1. Enrollment by school**" in grid["text"]
    assert "| School | Enrolled |\n| --- | --- |\n| North | 60 |" in grid["text"]
    assert grid["text"].rstrip().endswith("Counts at baseline.")
    # Moved, so not repeated as their own blocks.
    assert not any("Enrollment by school" in b["text"] for b in document["blocks"] if b is not grid)
    assert not any(b["text"].endswith("Counts at baseline.") for b in document["blocks"] if b is not grid)
    assert spanning["table_format"] == "html_preserving_spans"
    assert 'colspan="2"' in spanning["text"] and "<script" not in spanning["text"]


def test_figure_pixels_and_caption(document):
    (figure,) = by_kind(document, "picture")
    record = figure["figure"]
    assert record["path"].startswith("figures/") and record["data_url"].startswith("data:image/png;base64,")
    assert figure["text"].split("\n\n")[1] == f"![Source image, PDF page 2](<{record['path']}>)"
    assert "Figure 1. Score trend" in figure["text"]
    assert record["width"] > 0 and record["height"] > 0


def test_figure_without_pdf_is_reported_not_dropped():
    doc = pdf_parse.document_from_docling(synthetic_document(), None, doc_id="d" * 64)
    (figure,) = by_kind(doc, "picture")
    assert figure["figure"] is None and "pixels unavailable" in figure["text"]
    assert any("figure on PDF page 2 has no image (pixels unavailable)" in w for w in doc["warnings"])


def test_shared_caption_stays_in_place_and_is_linked(tmp_path):
    doc = synthetic_document()
    first, second = doc.tables
    second.captions.append(first.captions[0])  # two tables claim one caption
    parsed = pdf_parse.document_from_docling(doc, blank_pdf(tmp_path / "p.pdf"), doc_id="d" * 64)
    caption = next(b for b in parsed["blocks"] if b["kind"] == "caption" and "Enrollment" in b["text"])
    tables = by_kind(parsed, "table")
    assert all(caption["id"] in t["source_links"] for t in tables)
    assert all(f"(#{caption['anchor']})" in t["text"] for t in tables)
    selected = route.select_blocks(parsed, SECTION, JEV, scores_for(parsed, {tables[1]["id"]}))
    assert caption in selected


def test_parse_pdf_uses_converter_and_hashes_bytes(tmp_path):
    pdf = blank_pdf(tmp_path / "paper.pdf")

    class Result:
        class status:
            value = "success"
        errors = []
        document = synthetic_document()

    class Converter:
        def convert(self, path, raises_on_error):
            return Result()

    parsed = route.parse_pdf(pdf, converter=Converter())
    assert parsed["doc_id"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
    assert parsed["parser"]["status"] == "success"
    with pytest.raises(pdf_parse.ParseError):
        (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
        route.parse_pdf(tmp_path / "bad.pdf", converter=Converter())


# ------------------------------------------------------------------------ Jev
def test_jev_definition_uses_descriptions_never_rules():
    text = route.jev_definition(SECTION)
    assert text == (
        "Decide whether each target source block contributes evidence to study_design. "
        + route.JEV_PREAMBLE + "\n\nsetting: Where the study ran.\n\n"
        "enrollment: Pupil counts at enrollment, completion or analysis.\n"
        "Passages describing schools and pupils are relevant.")
    assert "Name the region" not in text and "before withdrawals" not in text


def test_field_without_about_is_not_described():
    section = copy.deepcopy(SECTION)
    section["fields"][0]["about"] = ""
    assert "setting:" not in route.jev_definition(section)
    section["about"] = ""
    section["fields"][1]["about"] = ""
    with pytest.raises(ValueError, match="nothing to judge"):
        route.jev_definition(section)


def test_jev_request_wire_format(document):
    request = route.jev_request(document, SECTION)
    assert route.JEV_ENDPOINT == "https://ai-gateway.vercel.sh/v1/evaluate"
    assert request["model"] == route.JEV_MODEL == "typesafe-ai/jev-1.14.0"
    assert set(request) == {"model", "state", "questions"}
    assert request["state"]["category_definition"] == route.jev_definition(SECTION)
    assert request["state"]["blocks"] == [{"id": b["id"], "text": b["text"]} for b in document["blocks"]]
    first = document["blocks"][0]["id"]
    assert request["questions"][first] == {"type": "boolean", "instructions": (
        f"For target block {first}, does its source text contribute any evidence under the shared "
        "category_definition? Assess this block, using other blocks only as context.")}
    json.dumps(request, allow_nan=False)


def test_cache_key_moves_with_descriptions_not_rules(document):
    key = route.jev_cache_key(document, SECTION)
    rule_edit = copy.deepcopy(SECTION)
    rule_edit["fields"][1]["rule"] = "Record the number analysed."
    rule_edit["rules"] = "Different section rules."
    rule_edit["threshold"] = 0.9
    assert route.jev_cache_key(document, rule_edit) == key
    about_edit = copy.deepcopy(SECTION)
    about_edit["fields"][1]["about"] = "Pupil counts."
    assert route.jev_cache_key(document, about_edit) != key
    note_edit = copy.deepcopy(SECTION)
    note_edit["about"] = "Other note."
    assert route.jev_cache_key(document, note_edit) != key


def test_long_papers_switch_to_long_context_then_refuse(document):
    big = copy.deepcopy(document)
    big["blocks"][3]["text"] += " filler" * 12000
    request = route.jev_request(big, SECTION)
    assert request["providerOptions"] == {"typesafe": {"longContext": True}}
    assert route.jev_size(request)["context_mode"] == "long"
    huge = copy.deepcopy(document)
    huge["blocks"][3]["text"] += " filler" * 50000
    with pytest.raises(route.JevRequestTooLarge):
        route.jev_request(huge, SECTION)


def _reply(document, value=0.5, **overrides):
    reply = {"model": route.JEV_MODEL, "answers": {
        b["id"]: {"type": "boolean", "probability": value} for b in document["blocks"]}}
    reply.update(overrides)
    return reply


def test_decode_scores_accepts_valid_replies(document):
    scores = route.decode_scores(_reply(document, 1), document)
    assert scores == {b["id"]: 1.0 for b in document["blocks"]}
    assert route.decode_scores(json.dumps(_reply(document)).encode(), document)


@pytest.mark.parametrize("damage", [
    lambda r: r.update(model="other/model"),
    lambda r: r["answers"].popitem(),
    lambda r: r["answers"].update({"block-999": {"type": "boolean", "probability": 0.1}}),
    lambda r: next(iter(r["answers"].values())).update(probability=1.5),
    lambda r: next(iter(r["answers"].values())).update(probability=True),
    lambda r: next(iter(r["answers"].values())).update(probability="0.5"),
    lambda r: next(iter(r["answers"].values())).update(type="number"),
])
def test_decode_scores_rejects_damaged_replies(document, damage):
    reply = _reply(document)
    damage(reply)
    with pytest.raises(ValueError):
        route.decode_scores(reply, document)


def test_decode_scores_rejects_duplicates_and_nan(document):
    first = document["blocks"][0]["id"]
    text = json.dumps(_reply(document))
    duplicate = text.replace('"answers": {', f'"answers": {{"{first}": {{"type": "boolean", "probability": 0}}, ', 1)
    with pytest.raises(ValueError, match="Duplicate"):
        route.decode_scores(duplicate, document)
    with pytest.raises(ValueError):
        route.decode_scores(text.replace("0.5", "NaN", 1), document)


# ------------------------------------------------------------------ selection
def test_whole_mode_sends_everything_without_scores(document):
    chosen = route.select_blocks(document, SECTION, {"mode": "whole"})
    assert chosen == document["blocks"]
    report = route.explain_selection(document, SECTION, {"mode": "whole"})
    assert report["mode"] == "whole" and report["share_sent"] == 1.0


def test_jev_selection_keeps_headings_in_order(document):
    enrolled = next(b for b in document["blocks"] if "120 pupils" in b["text"])
    report = route.explain_selection(document, SECTION, JEV, scores_for(document, {enrolled["id"]}))
    assert report["mode"] == "jev"
    assert report["selected_ids"] == enrolled["heading_ids"] + [enrolled["id"]]
    assert report["reasons"][enrolled["id"]] == ["jev_threshold"]
    assert report["reasons"][enrolled["heading_ids"][0]][0].startswith("containing_heading:")
    assert 0 < report["share_sent"] < 1


def test_section_threshold_overrides_and_reselects_without_rescoring(document):
    blocks = document["blocks"]
    scores = {b["id"]: 0.6 if "120 pupils" in b["text"] else 0.0 for b in blocks}
    assert len(route.select_blocks(document, SECTION, JEV, scores)) == 3
    strict = {**SECTION, "threshold": 0.7}
    assert route.explain_selection(document, strict, JEV, scores)["mode"] == "fallback"


def test_pins_keep_first_page_and_figures(document):
    pinned = {**JEV, "first_page": True, "figures": True}
    report = route.explain_selection(document, SECTION, pinned, scores_for(document))
    assert report["mode"] == "jev"
    page_one = [b["id"] for b in document["blocks"] if 1 in b["pages"]]
    (figure,) = by_kind(document, "picture")
    assert set(page_one) <= set(report["selected_ids"]) and figure["id"] in report["selected_ids"]
    assert report["reasons"][figure["id"]] == ["figure"]


def test_one_general_fallback_when_too_little_clears(document):
    title = document["blocks"][0]
    sparse = {**JEV, "minimum_bytes": 10_000}
    report = route.explain_selection(document, SECTION, sparse, scores_for(document, {title["id"]}))
    assert report["mode"] == "fallback"
    tables = [b["id"] for b in document["blocks"] if b["table"] or b["figure"]]
    assert set(tables) <= set(report["selected_ids"])
    reference = next(b for b in document["blocks"] if "fictional study" in b["text"])
    assert reference["id"] not in report["selected_ids"]
    # Same fallback for every section.
    other = {**SECTION, "key": "follow_up"}
    assert route.explain_selection(document, other, sparse, scores_for(document, {title["id"]})) == report


def test_selection_validates_inputs(document):
    with pytest.raises(ValueError, match="scores"):
        route.select_blocks(document, SECTION, JEV)
    with pytest.raises(ValueError, match="belong"):
        route.select_blocks(document, SECTION, JEV, {"block-001": 1.0})
    with pytest.raises(ValueError, match="Unknown routing"):
        route.select_blocks(document, SECTION, {**JEV, "treshold": 0.4}, scores_for(document))
    with pytest.raises(ValueError, match="mode"):
        route.select_blocks(document, SECTION, {"mode": "everything"})
    with pytest.raises(ValueError, match="threshold"):
        route.select_blocks(document, SECTION, {**JEV, "threshold": 2}, scores_for(document))


# ------------------------------------------------------------------- evidence
def test_evidence_text_marks_pages_and_gaps(document):
    blocks = document["blocks"]
    text = route.evidence_text([blocks[0], blocks[3], blocks[-1]])
    assert text.startswith("---\n\n**PDF page 1**\n\n" + blocks[0]["text"])
    assert text.count(route.GAP_MARKER) == 2 and "**PDF page 2**" in text


def test_evidence_input_interleaves_figures_after_their_links(document):
    blocks = document["blocks"]
    parts = route.evidence_input(blocks, before="Paper:\n\n")
    texts = "".join(p["text"] for p in parts if p["type"] == "input_text")
    assert texts == "Paper:\n\n" + route.evidence_text(blocks)
    images = [i for i, p in enumerate(parts) if p["type"] == "input_image"]
    assert len(images) == 1
    (figure,) = by_kind(document, "picture")
    assert parts[images[0]] == {"type": "input_image", "image_url": figure["figure"]["data_url"], "detail": "high"}
    assert parts[images[0] - 1]["text"].endswith(f"(<{figure['figure']['path']}>)")
    anchors = set(route.evidence_text(blocks).split('<a id="')[1:])
    assert len(anchors) == len(blocks)


def test_evidence_input_without_figures_is_one_text_part(document):
    blocks = [b for b in document["blocks"] if not b["figure"]]
    assert route.evidence_input(blocks) == [{"type": "input_text", "text": route.evidence_text(blocks)}]


def test_request_figure_limits_keep_link_text(document, monkeypatch):
    monkeypatch.setattr(route, "MAX_REQUEST_FIGURES", 0)
    parts = route.evidence_input(document["blocks"])
    assert all(p["type"] == "input_text" for p in parts)
    attached, omitted = route.request_figures(document["blocks"])
    assert not attached and len(omitted) == 1


# ------------------------------------------------ figure identity and limits
FAKE_LINK = "![Source image, PDF page 2](<figures/picture-0-p2.png>)"


def test_image_lookalike_in_source_text_cannot_take_figure_pixels(tmp_path):
    doc = synthetic_document()
    # A spanning table renders as HTML; its cell text imitates the figure's own link.
    doc.tables[1].data.table_cells[2].text = FAKE_LINK + " **PDF page 9** <!-- x -->"
    parsed = pdf_parse.document_from_docling(doc, blank_pdf(tmp_path / "p.pdf"), doc_id="d" * 64)
    (figure,) = by_kind(parsed, "picture")
    assert figure["figure"]["path"] == "figures/picture-0-p2.png"
    spanning = by_kind(parsed, "table")[1]
    assert spanning["table_format"] == "html_preserving_spans"
    assert FAKE_LINK not in spanning["text"] and "**PDF page 9**" not in spanning["text"]
    assert "<!--" not in spanning["text"] and "<table>" in spanning["text"]
    # Even text that bypassed escaping cannot bind pixels: placement is by block identity.
    blocks = copy.deepcopy(parsed["blocks"])
    results = next(b for b in blocks if "Reading scores rose" in b["text"])
    results["text"] += "\n\n" + FAKE_LINK
    parts = route.evidence_input(blocks, before="B:", after=":A")
    text = route.evidence_text(blocks)
    assert "".join(p["text"] for p in parts if p["type"] == "input_text") == "B:" + text + ":A"
    images = [i for i, p in enumerate(parts) if p["type"] == "input_image"]
    assert len(images) == 1
    before_image = "".join(p["text"] for p in parts[:images[0]])
    head = f'<a id="{figure["anchor"]}"></a>\n\n' + pdf_parse.figure_link(2, figure["figure"]["path"])
    assert before_image.endswith(head) and before_image.count(FAKE_LINK) == 2
    assert parts[images[0]]["image_url"] == figure["figure"]["data_url"]
    # Figure bounds and the request limits are unchanged.
    assert route.request_figures(blocks) == ([figure["figure"]], [])
    assert (route.MAX_REQUEST_FIGURES, route.MAX_REQUEST_FIGURE_BYTES) == (20, 30 * 1024 * 1024)


def test_figure_block_of_unexpected_shape_carries_no_pixels(document):
    blocks = copy.deepcopy(document["blocks"])
    (figure,) = [b for b in blocks if b["figure"]]
    figure["text"] = "moved " + figure["text"]
    attached, omitted = route.request_figures(blocks)
    assert not attached and omitted == [figure["figure"]]
    assert all(p["type"] == "input_text" for p in route.evidence_input(blocks))


def test_request_limit_says_which_images_were_not_attached(document, monkeypatch):
    monkeypatch.setattr(route, "MAX_REQUEST_FIGURES", 0)
    (figure,) = by_kind(document, "picture")
    text = route.evidence_text(document["blocks"])
    assert "![Source image" not in text
    assert "[Source image, PDF page 2: not attached to this request; the request's image limit was reached]" in text
    assert "Figure 1. Score trend" in text  # the caption is text from the PDF and stays
    assert f'<a id="{figure["anchor"]}"></a>' in text
    parts = route.evidence_input(document["blocks"])
    assert parts == [{"type": "input_text", "text": text}]


def test_paper_figure_limit_keeps_the_paper_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_parse, "DOCUMENT_MAX_FIGURES", 0)
    parsed = pdf_parse.document_from_docling(synthetic_document(), blank_pdf(tmp_path / "p.pdf"),
                                             doc_id="d" * 64)
    (figure,) = by_kind(parsed, "picture")
    assert figure["figure"] is None and "Figure 1. Score trend" in figure["text"]
    assert "image not kept: the paper's figure limit was reached" in figure["text"]
    assert any("kept their captions but not their images" in w for w in parsed["warnings"])


# ------------------------------------- partial parses and true Docling children
def child_caption_document():
    """Captions and footnotes as Docling's reading-order model writes them: children of their owner."""
    doc = DoclingDocument(name="x")
    for page in (1, 2):  # page 3 of the PDF never made it into the parse
        doc.add_page(page_no=page, size=Size(width=PAGE[0], height=PAGE[1]))
    doc.add_title("A fictional paper", prov=_prov(1, 40))
    empty = doc.add_table(data=_cells([["", ""], [" ", ""]]), prov=_prov(1, 100, 200))
    caption = doc.add_text(DocItemLabel.CAPTION, "Table 2. Scores by arm", parent=empty, prov=_prov(1, 90))
    empty.captions.append(caption.get_ref())
    note = doc.add_text(DocItemLabel.FOOTNOTE, "SD in brackets.", parent=empty, prov=_prov(1, 210))
    empty.footnotes.append(note.get_ref())
    picture = doc.add_picture(prov=_prov(2, 220, 400, 100, 300))
    figure_caption = doc.add_text(DocItemLabel.CAPTION, "Figure 2. Flow", parent=picture, prov=_prov(2, 420))
    picture.captions.append(figure_caption.get_ref())
    doc.add_text(DocItemLabel.TEXT, "Results follow.", prov=_prov(2, 500))
    return doc


class _Error:
    def __init__(self, message, page=None):
        self.error_message, self.page_no = message, page


def test_partial_parse_with_child_captions_and_an_empty_table(tmp_path):
    (tmp_path / "Private Folder").mkdir()
    pdf = blank_pdf(tmp_path / "Private Folder" / "secret-name.pdf", pages=3)

    class Result:
        class status:
            value = "partial_success"
        errors = [_Error("Page failed to parse.", 2), _Error(f"cannot open {pdf}\x00\nretry")]
        document = child_caption_document()

    class Converter:
        def convert(self, path, raises_on_error):
            return Result()

    parsed = route.parse_pdf(pdf, converter=Converter())
    assert parsed["format"] == route.DOCUMENT_FORMAT
    assert parsed["parser"]["status"] == "partial_success"
    assert parsed["page_count"] == 3 and parsed["missing_pages"] == [2, 3]
    table = by_kind(parsed, "table")[0]
    assert table["table_format"] == "empty" and "<table" not in table["text"] and "|" not in table["text"]
    assert "**Table 2. Scores by arm**" in table["text"] and table["text"].endswith("SD in brackets.")
    assert "[Table on PDF page 1; the parser recovered no cell text]" in table["text"]
    (figure,) = by_kind(parsed, "picture")
    assert "Figure 2. Flow" in figure["text"] and figure["figure"]
    assert sum("Table 2. Scores" in b["text"] for b in parsed["blocks"]) == 1
    assert sum("Figure 2. Flow" in b["text"] for b in parsed["blocks"]) == 1
    warnings = parsed["warnings"]
    assert warnings[0] == "Docling read this paper only in part; some content may be missing."
    assert "Docling could not finish part of this paper (PDF page 2): Page failed to parse." in warnings
    assert any("PDF pages 2, 3" in w for w in warnings)
    assert any("table on PDF page 1 has no cell text" in w for w in warnings)
    dumped = json.dumps(warnings)
    assert "secret-name" not in dumped and "Private Folder" not in dumped and str(tmp_path) not in dumped
    assert all(re.fullmatch(r"[^\x00-\x1f]{1,300}", w) for w in warnings)


def test_clean_warning_keeps_units_and_drops_paths():
    assert pdf_parse.clean_warning("dose mg/kg/day and 1/2 at /Users/x/papers/a.pdf") == (
        "dose mg/kg/day and 1/2 at <path>")
    assert pdf_parse.clean_warning("a\x00\n\tb " + "x" * 400).startswith("a b ")
    assert len(pdf_parse.clean_warning("x" * 400)) == pdf_parse.WARNING_MAX_CHARS


# ------------------------------------------------------------ parser version
def test_parser_version_binds_format_glyphs_versions_and_settings(monkeypatch, tmp_path):
    version = route.PARSER_VERSION
    assert version == pdf_parse.parser_version() and version.startswith(pdf_parse.FORMAT + "-")
    assert re.fullmatch(r"[A-Za-z0-9_.-]+", version)  # safe as a cache file name part
    assert route.DOCUMENT_FORMAT == pdf_parse.FORMAT
    assert pdf_parse.parser_version({"image_scale": 2.0}) != version
    monkeypatch.setattr(pdf_parse, "GLYPH_REPAIR_VERSION", "glyph-repair-v9")
    assert pdf_parse.parser_version() != version
    monkeypatch.undo()
    real = pdf_parse._versions()
    monkeypatch.setattr(pdf_parse, "_versions", lambda: {**real, "docling": "0.0.1"})
    assert pdf_parse.parser_version() != version
    monkeypatch.undo()
    monkeypatch.setattr(pdf_parse, "DEFAULT_SETTINGS", {**pdf_parse.DEFAULT_SETTINGS, "table_mode": "fast"})
    assert pdf_parse.parser_version() != version
    monkeypatch.undo()

    class Result:
        class status:
            value = "success"
        errors = []
        document = synthetic_document()

    class Converter:
        def convert(self, path, raises_on_error):
            return Result()

    parsed = route.parse_pdf(blank_pdf(tmp_path / "p.pdf"), converter=Converter())
    assert parsed["parser"]["version"] == route.PARSER_VERSION and parsed["missing_pages"] == []


# ----------------------------------------------------- per-section pins
BLANK = Path(__file__).resolve().parents[1] / "examples" / "blank"


def test_blank_starter_pins_resolve_per_section(document):
    review = config.load_review(BLANK)
    routing = review["routing"]
    assert routing["first_page"] == ["study_details"] and routing["figures"] == []
    details, outcomes = (config.section_by_key(review, k) for k in ("study_details", "outcomes"))
    scores = scores_for(document)
    pinned = route.explain_selection(document, details, routing, scores)
    assert pinned["mode"] == "jev" and pinned["policy"]["first_page"] is True
    page_one = {b["id"] for b in document["blocks"] if 1 in b["pages"]}
    assert page_one <= set(pinned["selected_ids"])
    plain = route.explain_selection(document, outcomes, routing, scores)
    assert plain["policy"]["first_page"] is False and plain["policy"]["figures"] is False
    assert plain["mode"] == "fallback"
    assert route.select_blocks(document, details, routing, scores) == [
        b for b in document["blocks"] if b["id"] in pinned["selected_ids"]]


@pytest.mark.parametrize("value, expected", [(True, True), (False, False), (["study_design"], True),
                                             (["other"], False), ([], False)])
def test_pins_accept_booleans_or_section_lists(document, value, expected):
    report = route.explain_selection(document, SECTION, {**JEV, "figures": value}, scores_for(document))
    assert report["policy"]["figures"] is expected


@pytest.mark.parametrize("value", ["yes", 1, None, ["study_design", 3]])
def test_pins_reject_other_values(document, value):
    with pytest.raises(ValueError, match="figures"):
        route.explain_selection(document, SECTION, {**JEV, "figures": value}, scores_for(document))
