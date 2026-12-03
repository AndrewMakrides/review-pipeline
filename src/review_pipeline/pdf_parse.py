"""Read one PDF locally into ordered, source-anchored evidence blocks.

Docling's standard pipeline does the layout, OCR and table-structure work on this
machine; no paper text leaves it. The first parse may download Docling's public
model weights (layout, table structure, OCR) into the models folder.

The result is a JSON-safe document::

    {"format": FORMAT, "doc_id": <sha256 of the PDF bytes>, "page_count": n,
     "missing_pages": [page numbers the parser could not read],
     "parser": {...}, "warnings": [...], "glyph_repair": {...},
     "blocks": [{"id", "index", "anchor", "kind", "text", "page", "pages", ...}]}

``warnings`` are short, human-readable sentences with file paths and control
characters removed, so they can be shown to reviewers as they are. A partial
conversion, a page the parser could not read, a table without cell text and a
figure whose pixels were not kept each add one.

Identity never depends on the PDF's name or folder: ``doc_id`` hashes the bytes,
block ``id`` is the reading-order position and ``anchor`` hashes the page and the
parser's own item reference, as in the meditation pipeline. Each block's text
starts with ``<a id="ANCHOR"></a>``, the ID an answer cites.

What one block holds, adapted from the meditation pipeline's assembled paper:

- a heading, paragraph or list item, with its text escaped so source characters
  cannot become Markdown or HTML syntax;
- a table, with the caption and footnotes the parser linked to it alone, the body
  as a pipe grid when the structure is a plain grid and as sanitised HTML keeping
  row and column spans otherwise;
- a figure, as an image link with its linked caption, and the cropped page pixels
  as a PNG data URL under ``figure``. The link (:func:`figure_link`) is the
  block's first line after its anchor; it is the only place those pixels belong.
  The caption under it is the PDF's text, not something read off the image. A
  figure whose pixels are not kept (missing PDF, unusable crop, too large, or
  past the paper's figure limit) keeps its block and caption, has
  ``figure: None`` and says why in plain text instead of an image link.

A caption or footnote the parser links to more than one table or figure stays at
its own reading position, and each table or figure that claims it carries a
``source_links`` entry to it, so selecting the table selects the caption too.
"""
from __future__ import annotations

import base64
import hashlib
import html
import importlib.metadata
import io
import json
import logging
import os
from pathlib import Path
import re
from contextlib import contextmanager

FORMAT = "review-pipeline-document-v2"

# Figure limits for one whole paper; a request attaches fewer (see route.py).
DOCUMENT_MAX_FIGURES = 60
DOCUMENT_MAX_FIGURE_BYTES = 120 * 1024 * 1024
MAX_FIGURE_BYTES = 10 * 1024 * 1024
MAX_FIGURE_SIDE = 8192

DEFAULT_SETTINGS = {
    "ocr_language": "latin",
    "force_full_page_ocr": False,
    "table_mode": "accurate",
    "do_cell_matching": True,
    "device": "cpu",
    "num_threads": 4,
    "image_scale": 1.7,
}

HEADING_KINDS = {"title", "section_header"}
BIBLIOGRAPHY = re.compile(r"^(?:references|bibliography)\s*$", re.I)
METHODS = re.compile(
    r"^(?:methods|materials\s+and\s+methods|study\s+design|setting|ethics)(?:\s*[:—–-].*)?$", re.I)


class ParseError(RuntimeError):
    """The PDF could not be read into a usable document."""


# ---------------------------------------------------------------- glyph repair
# Some journals set minus and equals from fonts without a Unicode mapping; the
# text layer then carries NUL for minus ("\x000.52") and "¼" for equals
# ("P ¼ 0.007"). Rules are narrow so a genuine quarter is left alone.
GLYPH_REPAIR_VERSION = "glyph-repair-v1"
_MINUS = "−"
_EQUALS = re.compile(r"(?<=[A-Za-z0-9)²βηχ])( ?)¼( ?)(?=[0-9<>+.\-−\x00])")
_NUL_MINUS = re.compile(r"\x00(?=[0-9.])")
_NUL_OTHER = re.compile(r"\x00")
_GLYPH_COUNTS = ("minus_repaired", "equals_repaired", "nul_dropped")


def repair_text(text, totals=None):
    """Return the repaired text; add what changed to ``totals`` when given."""
    if not text or ("\x00" not in text and "¼" not in text):
        return text
    text, equals = _EQUALS.subn(r"\1=\2", text)
    text, minus = _NUL_MINUS.subn(_MINUS, text)
    text, dropped = _NUL_OTHER.subn("", text)
    if totals is not None:
        totals["equals_repaired"] += equals
        totals["minus_repaired"] += minus
        totals["nul_dropped"] += dropped
    return text


def _repair_document(document):
    totals = {name: 0 for name in _GLYPH_COUNTS}
    for item in getattr(document, "texts", None) or []:
        # Count what the reader sees (text); keep orig consistent without double counting.
        for name, counts in (("text", totals), ("orig", None)):
            value = getattr(item, name, None)
            if isinstance(value, str) and value:
                setattr(item, name, repair_text(value, counts))
    for table in getattr(document, "tables", None) or []:
        for cell in getattr(getattr(table, "data", None), "table_cells", None) or []:
            if isinstance(cell.text, str) and cell.text:
                cell.text = repair_text(cell.text, totals)
    return {"version": GLYPH_REPAIR_VERSION, **totals}


# ------------------------------------------------------------------- rendering
def anchor_for(page, self_ref):
    """The printed source ID: page plus the parser's item reference, never the file."""
    return "source-" + hashlib.sha256((str(page) + self_ref).encode()).hexdigest()[:20]


def escape(value):
    """Escape source syntax, not scientific characters or numerical punctuation."""
    value = html.escape(value, quote=False)
    return re.sub(r"([\\`*_{}\[\]|])", r"\\\1", value)


class _SafeTable:
    """Keep table structure and spans; drop every other tag and attribute."""
    allowed = {"table", "thead", "tbody", "tfoot", "tr", "th", "td", "p", "br",
               "b", "strong", "i", "em", "sup", "sub"}

    def __call__(self, value):
        from html.parser import HTMLParser
        allowed, out = self.allowed, []

        class Parser(HTMLParser):
            blocked = 0

            def handle_starttag(self, tag, attrs):
                if tag in {"script", "style", "caption"}:
                    self.blocked += 1
                if self.blocked or tag not in allowed:
                    return
                safe = "".join(f' {name}="{int(v)}"' for name, v in attrs
                               if name in {"rowspan", "colspan"} and v and v.isdigit()
                               and 0 < int(v) <= 10000)
                out.append(f"<{tag}{safe}>")

            def handle_endtag(self, tag):
                if tag in {"script", "style", "caption"}:
                    self.blocked = max(0, self.blocked - 1)
                    return
                if not self.blocked and tag in allowed and tag != "br":
                    out.append(f"</{tag}>")

            def handle_data(self, data):
                if not self.blocked:
                    # Source text, escaped like any other: cell text cannot become
                    # markup, an image link or a page or anchor cue.
                    out.append(escape(data))

        parser = Parser(convert_charrefs=True)
        parser.feed(value)
        parser.close()
        return "".join(out)


safe_table_html = _SafeTable()


def _grid(data):
    """A pipe grid only when the parsed structure proves a plain grid."""
    cells, rows, cols = data.table_cells, data.num_rows, data.num_cols
    if not rows or not cols or any(c.row_span != 1 or c.col_span != 1 for c in cells):
        return None
    headers = [c for c in cells if c.column_header]
    if len(headers) != cols or any(c.start_row_offset_idx != 0 for c in headers):
        return None
    grid, seen = [[""] * cols for _ in range(rows)], set()
    for c in cells:
        r, k = c.start_row_offset_idx, c.start_col_offset_idx
        if not (0 <= r < rows and 0 <= k < cols) or (r, k) in seen:
            return None
        grid[r][k] = c.text
        seen.add((r, k))
    if len(seen) != rows * cols:
        return None
    return grid


def table_body(table, document):
    """(text, format): Markdown for a plain grid, sanitised HTML keeping spans otherwise.

    A table whose cells hold no text renders as ``("", "empty")``, never an empty grid
    or ``<table>``.
    """
    cells = getattr(getattr(table, "data", None), "table_cells", None) or []
    if not any(isinstance(c.text, str) and c.text.strip() for c in cells):
        return "", "empty"
    grid = _grid(table.data)
    if grid:
        def line(values):
            return "| " + " | ".join(escape(v).replace("\n", "<br>") for v in values) + " |"
        lines = [line(grid[0]), line(["---"] * len(grid[0])), *(line(r) for r in grid[1:])]
        return "\n".join(lines), "markdown"
    rendered = safe_table_html(table.export_to_html(doc=document, add_caption=False))
    tables = [t for t in re.findall(r"<table>.*?</table>", rendered, flags=re.S)
              if re.sub(r"<[^>]*>", "", t).strip()]
    if not tables:
        return "", "empty"
    return "\n".join(tables), "html_preserving_spans"


# --------------------------------------------------------------------- figures
def _figure_png(pdf, cache, page_no, bbox, scale):
    """Crop the rendered page to the figure's box; None when the box is unusable."""
    if pdf is None or not 1 <= page_no <= len(pdf):
        return None
    if page_no not in cache:
        page = pdf[page_no - 1]
        bitmap = page.render(scale=scale)
        cache[page_no] = (bitmap.to_pil().copy(), page.get_size()[1])
        bitmap.close()
        page.close()
    image, height = cache[page_no]
    box = bbox.to_top_left_origin(page_height=height)
    crop_box = (max(0, int(box.l * scale)), max(0, int(box.t * scale)),
                min(image.width, int(box.r * scale)), min(image.height, int(box.b * scale)))
    if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
        return None
    buffer = io.BytesIO()
    image.crop(crop_box).save(buffer, format="PNG")
    return buffer.getvalue()


def figure_link(page, path):
    """The image link a figure block carries; route attaches pixels right after it."""
    return f"![Source image, PDF page {page}](<{path}>)"


def _figure_record(name, png):
    """The figure record, or None when the crop is past the per-figure limits."""
    from PIL import Image
    with Image.open(io.BytesIO(png)) as picture:
        width, height = picture.size
    if len(png) > MAX_FIGURE_BYTES or not (0 < width <= MAX_FIGURE_SIDE and 0 < height <= MAX_FIGURE_SIDE):
        return None
    return {"path": "figures/" + name, "sha256": hashlib.sha256(png).hexdigest(),
            "bytes": len(png), "width": width, "height": height,
            "data_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}


# -------------------------------------------------------------------- warnings
_PATHS = re.compile(r"(?<![\w.])(?:[A-Za-z]:\\|~?/)[^\s'\"]*[/\\][^\s'\"]*")
WARNING_MAX_CHARS = 300


def clean_warning(message, private=()):
    """One warning as a short readable line: no control characters, no file paths."""
    text = str(message)
    for value in private:
        if value:
            text = text.replace(str(value), "<pdf>")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = _PATHS.sub("<path>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= WARNING_MAX_CHARS else text[:WARNING_MAX_CHARS - 1] + "…"


def _clean_warnings(warnings, private=()):
    out = []
    for message in warnings:
        text = clean_warning(message, private)
        if text and text not in out:
            out.append(text)
    return out


def _conversion_errors(errors):
    """Docling ``ErrorItem``s as (sentence, page number or None)."""
    found = []
    for error in errors or []:
        message = getattr(error, "error_message", None)
        page = getattr(error, "page_no", None)
        page = page if type(page) is int and page > 0 else None
        if message is None:
            found.append((str(error), None))
            continue
        where = f" (PDF page {page})" if page else ""
        found.append((f"Docling could not finish part of this paper{where}: {message}", page))
    return found


# -------------------------------------------------------------------- assembly
def _refs(item, name):
    return [ref.cref for ref in getattr(item, name, None) or []]


def _resolve_text(document, cref):
    from docling_core.types.doc import RefItem
    try:
        target = RefItem(cref=cref).resolve(document)
    except Exception:  # noqa: BLE001 - a dangling reference is reported, not fatal
        return None
    return getattr(target, "text", None)


def document_from_docling(document, pdf_path=None, *, doc_id, parser=None, warnings=(),
                          image_scale=DEFAULT_SETTINGS["image_scale"], failed_pages=()):
    """Convert a parsed DoclingDocument into the JSON-safe block document.

    ``pdf_path`` supplies figure pixels; without it figures keep their captions
    and a warning says their pixels are missing. ``failed_pages`` are pages the
    converter reported it could not read. The DoclingDocument is repaired in place
    (glyph repair) before rendering.
    """
    warnings = list(warnings)
    glyphs = _repair_document(document)
    items = [item for item, _level in document.iterate_items()]
    body_refs = {item.self_ref for item in items}

    # Captions and footnotes that exactly one table or figure claims move into it.
    claims = {}
    owners = [item for item in items if item.self_ref.startswith(("#/tables/", "#/pictures/"))]
    for owner in owners:
        for cref in dict.fromkeys(_refs(owner, "captions") + _refs(owner, "footnotes")):
            claims.setdefault(cref, []).append(owner.self_ref)
    moved = {cref for cref, who in claims.items() if len(who) == 1}

    pdf = None
    if pdf_path is not None:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(pdf_path))
    page_cache, figure_total, figure_count, over_limit = {}, 0, 0, 0
    parsed_pages = {int(n) for n in (document.pages or {})}
    page_count = len(pdf) if pdf is not None else max(parsed_pages, default=0)
    # Pages the PDF has but the parse lacks, and pages the converter says it could not read.
    missing_pages = {n for n in range(1, page_count + 1) if n not in parsed_pages}
    missing_pages = sorted(missing_pages | {n for n in failed_pages if type(n) is int and n > 0})
    if missing_pages:
        warnings.append("The parser could not read PDF page" + ("s " if len(missing_pages) > 1 else " ")
                        + ", ".join(map(str, missing_pages)) + "; their text, tables and figures are missing.")
    blocks, anchors_by_ref, pending_links, seen_anchors = [], {}, [], set()
    heading_seen = False
    try:
        for item in items:
            ref = item.self_ref
            if ref in moved:
                continue
            kind = str(getattr(getattr(item, "label", None), "value", getattr(item, "label", "text")))
            prov = list(getattr(item, "prov", None) or [])
            pages = sorted({p.page_no for p in prov})
            page = prov[0].page_no if prov else None
            anchor = anchor_for(page if page is not None else "", ref)
            if anchor in seen_anchors:
                raise ParseError("Two source items share one anchor: " + ref)
            anchors_by_ref[ref] = anchor
            seen_anchors.add(anchor)
            block = {"kind": kind, "page": page, "pages": pages, "source_ref": ref,
                     "anchor": anchor, "level": 0, "table": False, "figure": None,
                     "source_links": []}
            parts = []
            if ref.startswith("#/tables/"):
                block["table"] = True
                captions = [c for c in _refs(item, "captions")]
                notes = [c for c in _refs(item, "footnotes")]
                for cref in captions:
                    text = _resolve_text(document, cref)
                    if cref in moved and text:
                        parts.append("**" + escape(text) + "**")
                body, form = table_body(item, document)
                block["table_format"] = form
                if body:
                    parts.append(body)
                else:
                    parts.append(f"[Table on PDF page {page}; the parser recovered no cell text]")
                    warnings.append(f"A table on PDF page {page} has no cell text; "
                                    "check the PDF for its values.")
                for cref in notes:
                    text = _resolve_text(document, cref)
                    if cref in moved and text:
                        parts.append(escape(text))
                for cref in dict.fromkeys(captions + notes):
                    if cref not in moved:
                        pending_links.append((len(blocks), cref))
                if any(c.row_span > 1 or c.col_span > 1 for c in item.data.table_cells):
                    block["notes"] = ["merged cells kept as HTML spans"]
            elif ref.startswith("#/pictures/"):
                caption = [_resolve_text(document, c) for c in _refs(item, "captions") if c in moved]
                caption = "\n".join(escape(t) for t in caption if t)
                for cref in _refs(item, "captions") + _refs(item, "footnotes"):
                    if cref not in moved:
                        pending_links.append((len(blocks), cref))
                png = None
                if prov and pdf is not None:
                    png = _figure_png(pdf, page_cache, prov[0].page_no, prov[0].bbox, image_scale)
                number = ref.rsplit("/", 1)[-1]
                record = _figure_record(f"picture-{number}-p{page}.png", png) if png else None
                if record is not None and (figure_count >= DOCUMENT_MAX_FIGURES
                                           or figure_total + record["bytes"] > DOCUMENT_MAX_FIGURE_BYTES):
                    # Past the paper's figure limit: keep the block, drop only the pixels.
                    over_limit += 1
                    parts.append(f"[Figure on PDF page {page}; image not kept: "
                                 "the paper's figure limit was reached]")
                elif record is not None:
                    figure_count += 1
                    figure_total += record["bytes"]
                    block["figure"] = record
                    parts.append(figure_link(page, record["path"]))
                else:
                    why = "image too large" if png else "pixels unavailable"
                    warnings.append(f"A figure on PDF page {page} has no image ({why}); "
                                    "its caption is kept.")
                    parts.append(f"[Figure on PDF page {page}; {why}]")
                if caption:
                    parts.append(caption)
                for cref in _refs(item, "footnotes"):
                    text = _resolve_text(document, cref)
                    if cref in moved and text:
                        parts.append(escape(text))
            else:
                value = getattr(item, "text", "") or ""
                if kind in HEADING_KINDS:
                    # The first heading is the paper's title; Docling levels are unreliable.
                    block["level"] = 1 if not heading_seen else 2
                    heading_seen = True
                    parts.append("#" * block["level"] + " " + escape(value))
                    block["heading"] = value.strip()
                elif kind == "list_item":
                    marker = getattr(item, "marker", "") or ""
                    marker = marker if re.fullmatch(r"\d+[.)]", marker) else "-"
                    parts.append(marker + " " + escape(value))
                else:
                    parts.append(escape(value))
            block["text"] = f'<a id="{anchor}"></a>\n\n' + "\n\n".join(p for p in parts if p)
            blocks.append(block)
    finally:
        if pdf is not None:
            pdf.close()

    for index, cref in pending_links:
        target = anchors_by_ref.get(cref)
        if target is None:
            # The parser linked text that is not in the body; keep it with the owner.
            text = _resolve_text(document, cref)
            if text:
                blocks[index]["text"] += "\n\n> Linked context outside the reading order: " + escape(text)
            continue
        if target not in blocks[index]["source_links"]:
            page = next(b["page"] for b in blocks if b["anchor"] == target)
            blocks[index]["source_links"].append(target)
            blocks[index]["text"] += (f"\n\n> Linked caption or note: [source text on PDF page {page}]"
                                      f"(#{target}), kept at its source position.")
    missing = [r for r in moved if r not in body_refs and not _resolve_text(document, r)]
    if missing:
        warnings.append(f"{len(missing)} linked caption(s) or note(s) have no text.")
    if over_limit:
        warnings.append(f"{over_limit} figure(s) past the paper's limit ({DOCUMENT_MAX_FIGURES} figures, "
                        f"{DOCUMENT_MAX_FIGURE_BYTES // (1024 * 1024)} MB) kept their captions "
                        "but not their images.")

    _structure(blocks)
    width = max(3, len(str(len(blocks))))
    for index, block in enumerate(blocks):
        block["id"] = f"block-{index + 1:0{width}d}"
        block["index"] = index
        block["bytes"] = len(block["text"].encode("utf-8"))
        block["sha256"] = hashlib.sha256(block["text"].encode("utf-8")).hexdigest()
    by_anchor = {b["anchor"]: b["id"] for b in blocks}
    for block in blocks:
        block["heading_ids"] = [by_anchor[a] for a in block.pop("heading_anchors")]
        block["source_links"] = [by_anchor[a] for a in block["source_links"]]
        block["heading_instance"] = block["heading_ids"][-1] if block["heading_ids"] else None
    keys = ("id", "index", "anchor", "kind", "text", "page", "pages", "level", "heading_ids",
            "heading_instance", "section", "bibliography", "method_section", "table", "figure",
            "source_links", "source_ref", "bytes", "sha256", "table_format", "notes")
    ordered = [{key: block[key] for key in keys if key in block} for block in blocks]
    private = (pdf_path, Path(pdf_path).name) if pdf_path is not None else ()
    return {"format": FORMAT, "doc_id": doc_id, "page_count": page_count,
            "missing_pages": missing_pages, "parser": dict(parser or {}),
            "warnings": _clean_warnings(warnings, private), "glyph_repair": glyphs,
            "blocks": ordered}


def _structure(blocks):
    """Heading ancestry by level, the enclosing section title, bibliography and methods flags."""
    stack = []
    for block in blocks:
        if block["level"]:
            stack = [h for h in stack if h["level"] < block["level"]]
            stack.append({"anchor": block["anchor"], "level": block["level"], "title": block["heading"]})
        block["heading_anchors"] = [h["anchor"] for h in stack]
        titles = [h["title"] for h in stack]
        block["section"] = next((h["title"] for h in reversed(stack) if h["level"] > 1),
                                "Publication front matter")
        block["bibliography"] = any(BIBLIOGRAPHY.fullmatch(t) for t in titles)
        block["method_section"] = any(METHODS.fullmatch(t) for t in titles)
        block.pop("heading", None)


# ---------------------------------------------------------------------- docling
_CONVERTERS = {}


def default_models_dir():
    root = os.environ.get("REVIEW_PIPELINE_MODELS")
    if root:
        return Path(root).expanduser()
    return Path.home() / ".cache" / "review-pipeline" / "models"


def _versions():
    names = ("docling", "docling-core", "docling-parse", "docling-ibm-models", "pypdfium2")
    versions = {}
    for name in names:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def parser_version(settings=None):
    """A cache key for parsed documents: format, glyph repair, figure limits, the
    parser library versions and the parse settings. Any change gives a new value."""
    identity = {"format": FORMAT, "glyph_repair": GLYPH_REPAIR_VERSION, "versions": _versions(),
                "settings": {**DEFAULT_SETTINGS, **(settings or {})},
                "limits": [DOCUMENT_MAX_FIGURES, DOCUMENT_MAX_FIGURE_BYTES, MAX_FIGURE_BYTES,
                           MAX_FIGURE_SIDE, WARNING_MAX_CHARS]}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]
    return f"{FORMAT}-{digest}"


def _converter(settings, models_dir):
    key = (str(models_dir), tuple(sorted(settings.items())))
    if key in _CONVERTERS:
        return _CONVERTERS[key]
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        OcrMode, PdfPipelineOptions, RapidOcrOptions, TableFormerMode)
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.utils.model_downloader import download_models

    assets = Path(models_dir) / ("docling-" + str(_versions()["docling"]))
    ready = assets / f".ready-{settings['ocr_language']}"
    if not ready.exists():
        # Public model weights only; no paper content is sent anywhere.
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        download_models(output_dir=assets, with_layout=True, with_tableformer=True,
                        with_code_formula=False, with_picture_classifier=False,
                        with_rapidocr=True,
                        rapidocr_models=[f"onnxruntime:{settings['ocr_language']}"], progress=True)
        ready.parent.mkdir(parents=True, exist_ok=True)
        ready.write_text("ok\n")
    options = PdfPipelineOptions(artifacts_path=assets)
    options.do_ocr = True
    options.ocr_options = RapidOcrOptions(
        backend="onnxruntime", lang=[settings["ocr_language"]],
        mode=OcrMode.FULL_PAGE if settings["force_full_page_ocr"] else OcrMode.DEFAULT)
    options.do_table_structure = True
    options.table_structure_options.mode = TableFormerMode(settings["table_mode"])
    options.table_structure_options.do_cell_matching = settings["do_cell_matching"]
    options.accelerator_options = AcceleratorOptions(
        device=settings["device"], num_threads=settings["num_threads"])
    options.enable_remote_services = False
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    converter.initialize_pipeline(InputFormat.PDF)
    _CONVERTERS[key] = converter
    return converter


@contextmanager
def _captured_warnings():
    messages = []

    class Collector(logging.Handler):
        def emit(self, record):
            if record.name.lower().startswith(("docling", "rapidocr")):
                messages.append(f"{record.name}: {record.getMessage()}")

    handler = Collector(level=logging.WARNING)
    loggers = [logging.getLogger(), logging.getLogger("RapidOCR")]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield messages
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def parse_pdf(path, *, models_dir=None, settings=None, converter=None):
    """Parse one PDF locally; see the module docstring for the result."""
    path = Path(path)
    data = path.read_bytes()
    if not data.startswith(b"%PDF"):
        raise ParseError("Not a PDF file")
    settings = {**DEFAULT_SETTINGS, **(settings or {})}
    unknown = set(settings) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError("Unknown parse settings: " + ", ".join(sorted(unknown)))
    parse_settings = {k: v for k, v in settings.items() if k != "image_scale"}
    if converter is None:
        converter = _converter(parse_settings, Path(models_dir) if models_dir else default_models_dir())
    with _captured_warnings() as library_warnings:
        result = converter.convert(path, raises_on_error=False)
    status = getattr(getattr(result, "status", None), "value", str(getattr(result, "status", "")))
    errors = _conversion_errors(getattr(result, "errors", None))
    warnings = [message for message, _page in errors] + library_warnings
    document = getattr(result, "document", None)
    if status not in ("success", "partial_success") or document is None:
        raise ParseError(f"Docling could not read this PDF (status {status})")
    if status != "success":
        warnings.insert(0, "Docling read this paper only in part; some content may be missing.")
    parser = {"name": "docling", "version": parser_version(settings), "versions": _versions(),
              "settings": settings, "status": status}
    return document_from_docling(document, path, doc_id=hashlib.sha256(data).hexdigest(),
                                 parser=parser, warnings=warnings,
                                 image_scale=settings["image_scale"],
                                 failed_pages=[page for _message, page in errors if page])
