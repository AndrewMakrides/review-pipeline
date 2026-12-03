"""Prepare, confirm, run and resume a batch of papers under one frozen review.

A batch folder is self-contained and portable. ``batch.json`` freezes the review
(settings, sections, fields and column order; never a key value) and the list of
papers; each paper keeps its parsed text, and each section keeps its requests,
every attempt, every raw response and the answer read from it. Paths inside the
batch are relative, so the folder can be moved and still exported or reported.

Each call is recorded before it is sent. A call whose answer was lost after it
was sent may have been charged: it is marked ``uncertain`` and only sent again
when the researcher asks (``resume --resend-uncertain``). Calls that certainly
never reached the provider, and rate-limit or server errors, are retried a few
times. A received answer that hit the output limit gets one retry at low
reasoning effort; a received answer that cannot be read gets one repeat; a
readable refusal is kept as a refusal and never repeated. Every logical call has
a fixed cap on attempts that could be charged (:func:`attempt_caps`), shown
before confirmation and enforced here.

A section that can never succeed under the batch's frozen settings (a request
the endpoint rejects as too large, a paper too long for Jev, no passages
selected, a refusal, an output limit still hit at low effort) is marked failed
and ``terminal``: resuming does not send it again; a new run with changed
settings is needed.

Platforms: macOS, Linux and Windows. The one-process-per-batch lock uses
``fcntl`` on POSIX systems and ``msvcrt`` on Windows.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time
from urllib.parse import urlsplit

from . import answers, provider

try:                                  # POSIX
    import fcntl
except ImportError:                   # pragma: no cover - Windows
    fcntl = None
try:                                  # Windows
    import msvcrt
except ImportError:
    msvcrt = None

VERSION = "review-batch-v1"
MAX_TRANSPORT_RETRIES = 2
MAX_RETRY_WAIT_S = 60.0
# Token estimates: about one token per three characters of text. Cautious for English
# prose, but a tokeniser can do worse, so this is an estimate and never a limit.
CHARS_PER_TOKEN_ESTIMATE = 3
REQUEST_OVERHEAD_TOKENS = 200
SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_PARSE_WARNINGS = 20
MAX_WARNING_CHARS = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class BatchError(Exception):
    """A problem the researcher can act on; the message says what and where."""


# ---------------------------------------------------------------- small helpers

def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utf8(text):
    """UTF-8 bytes; a lone surrogate (legal as a JSON escape) is kept losslessly, not refused."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass")


def digest(value):
    return hashlib.sha256(_utf8(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")))).hexdigest()


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path, value):
    """Atomic, fsynced JSON write: a reader sees the old file or the new one, never half.

    Text that UTF-8 cannot carry (a lone surrogate a provider sent as a JSON escape) is
    written with JSON escapes instead, so it reads back exactly as it came.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        data = (json.dumps(value, indent=2, ensure_ascii=True) + "\n").encode("ascii")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default=None):
    path = Path(path)
    if not path.is_file():
        return default
    return provider.strict_json(path.read_text(encoding="utf-8"))


def default_root(cwd=None):
    """``review-runs`` under the current folder: batches and the shared cache live there."""
    return Path(cwd or Path.cwd()).resolve() / "review-runs"


def _dir_name(key, index):
    return key if SAFE_NAME.match(str(key)) else f"section-{index:02d}"


# ---------------------------------------------------------------- frozen record

def _seal(body):
    return {**body, "seal_sha256": digest(body)}


def load_batch(batch_dir):
    """The frozen batch record, after checking it was not edited since it was written."""
    batch_dir = Path(batch_dir)
    path = batch_dir / "batch.json"
    if not path.is_file():
        raise BatchError(f"{batch_dir} is not a batch folder (no batch.json).")
    try:
        record = read_json(path)
    except ValueError as exc:
        raise BatchError(f"{path} is not readable JSON: {exc}") from None
    if not isinstance(record, dict) or record.get("version") != VERSION:
        raise BatchError(f"{path} was written by an unknown version of this tool.")
    body = {k: v for k, v in record.items() if k != "seal_sha256"}
    if record.get("seal_sha256") != digest(body):
        raise BatchError(f"{path} was changed after the batch was created; it can no longer be trusted.")
    return body


def section_dir(batch_dir, paper, section_entry):
    return Path(batch_dir) / "papers" / paper["id"] / section_entry["dir"]


def columns_for(review):
    return [{"section": s["key"], "section_title": s.get("title") or s["key"], "field": f["key"],
             "heading": f.get("heading") or f["key"], "type": f.get("type", "text")}
            for s in review["sections"] for f in s["fields"]]


def review_changes(frozen, current):
    """Plain sentences naming what differs between the frozen review and the review folder now."""
    changes = []
    for key in ("topic", "shared_rules"):
        if frozen.get(key) != current.get(key):
            changes.append(f"{key.replace('_', ' ')} changed")
    for group in ("provider", "routing"):
        a, b = frozen.get(group) or {}, current.get(group) or {}
        for name in sorted(set(a) | set(b)):
            if a.get(name) != b.get(name):
                changes.append(f"{group}.{name} changed")
    if frozen.get("workers") != current.get("workers"):
        changes.append("workers changed")
    old = {s["key"]: s for s in frozen.get("sections", [])}
    new = {s["key"]: s for s in current.get("sections", [])}
    for key in old:
        if key not in new:
            changes.append(f"section {key} removed")
            continue
        parts = sorted(name for name in set(old[key]) | set(new[key])
                       if name != "fields" and old[key].get(name) != new[key].get(name))
        if [f.get("key") for f in old[key]["fields"]] != [f.get("key") for f in new[key]["fields"]]:
            parts.append("field list")
        else:
            for a, b in zip(old[key]["fields"], new[key]["fields"]):
                for name in sorted(set(a) | set(b)):
                    if a.get(name) != b.get(name):
                        parts.append(f"{a['key']}.{name}")
        if parts:
            changes.append(f"section {key}: " + ", ".join(parts) + " changed")
    for key in new:
        if key not in old:
            changes.append(f"section {key} added")
    if [s["key"] for s in frozen.get("sections", [])] != [s["key"] for s in current.get("sections", [])] \
            and set(old) == set(new):
        changes.append("section order changed")
    return changes


# ---------------------------------------------------------------- names and file errors

def display_name(name):
    """A file name safe to print and save: control characters become ``?``."""
    return _CONTROL.sub("?", str(name))


def os_reason(exc):
    """A short, path-free reason for an operating-system error."""
    code = getattr(exc, "errno", None)
    if code in (errno.ENOENT, errno.ENOTDIR):
        return "it disappeared or is a broken link"
    if code in (errno.EACCES, errno.EPERM):
        return "permission denied"
    if code == errno.ELOOP:
        return "a link that points to itself"
    if code == errno.EISDIR:
        return "it is a folder"
    name = errno.errorcode.get(code) if isinstance(code, int) else None
    return f"operating-system error {name}" if name else f"operating-system error ({type(exc).__name__})"


def sanitize_warnings(warnings, private=()):
    """Parser warnings fit to show reviewers: text only, no paths, no control characters, bounded."""
    if not isinstance(warnings, (list, tuple)):
        return []
    clean = []
    for item in warnings:
        if not isinstance(item, str):
            continue
        text = item
        for secret in sorted((str(x) for x in private if x), key=len, reverse=True):
            text = text.replace(secret, "the PDF")
        text = " ".join(_CONTROL.sub(" ", text).split())
        if not text:
            continue
        if len(text) > MAX_WARNING_CHARS:
            text = text[:MAX_WARNING_CHARS - 1] + "…"
        if text not in clean:
            clean.append(text)
    if len(clean) > MAX_PARSE_WARNINGS:
        clean = clean[:MAX_PARSE_WARNINGS] + [f"{len(clean) - MAX_PARSE_WARNINGS} more warning(s) not shown."]
    return clean


def parse_complete(document):
    """True when the parser read every page: only such a parse may be reused from the cache."""
    parser = document.get("parser") if isinstance(document.get("parser"), dict) else {}
    return parser.get("status") in (None, "success") and not document.get("missing_pages")


# ---------------------------------------------------------------- caches

class Cache:
    """Parsed papers by PDF content and Jev scores by request content, shared across batches.

    A parsed paper is reused only when it was written for the same parser identity
    (``parser_id``: route.PARSER_VERSION for the built-in parser), has the expected
    document format, its content hash still matches, it belongs to these PDF bytes and
    it is complete. Partial parses are used for their batch but never stored.
    """

    def __init__(self, root, *, parser_id=None, document_format=None):
        self.root = Path(root)
        self.parser_id = parser_id
        self.document_format = document_format

    def _path(self, sha256):
        tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(self.parser_id or "unknown"))[:120]
        return self.root / "parsed" / f"{sha256}-{tag}.json"

    def document(self, sha256):
        if self.parser_id is None:
            return None
        try:
            value = read_json(self._path(sha256))
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(value, dict) or value.get("pdf_sha256") != sha256 \
                or value.get("parser_id") != self.parser_id:
            return None
        document = value.get("document")
        if not isinstance(document, dict) or not isinstance(document.get("blocks"), list):
            return None
        if value.get("document_sha256") != digest(document) or value.get("document_format") != document.get("format"):
            return None
        if self.document_format is not None:
            parser = document.get("parser") if isinstance(document.get("parser"), dict) else {}
            if document.get("format") != self.document_format or parser.get("version") != self.parser_id \
                    or document.get("doc_id") != sha256:
                return None
        if not parse_complete(document):
            return None
        return document

    def put_document(self, sha256, document):
        """Store a complete parse; partial ones are not reusable. Returns whether it was stored."""
        if self.parser_id is None or not parse_complete(document):
            return False
        try:
            write_json(self._path(sha256), {"pdf_sha256": sha256, "parser_id": self.parser_id,
                                            "document_format": document.get("format"),
                                            "document_sha256": digest(document), "document": document})
        except OSError:
            return False                      # a cache that cannot be written only costs a re-parse
        return True

    @staticmethod
    def jev_key(endpoint, body):
        return digest({"endpoint": endpoint, "request": body})

    def scores(self, key):
        try:
            value = read_json(self.root / "jev" / f"{key}.json")
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(value, dict) or value.get("key") != key or not isinstance(value.get("scores"), dict):
            return None
        return value["scores"]

    def put_scores(self, key, scores):
        try:
            write_json(self.root / "jev" / f"{key}.json", {"key": key, "scores": scores, "saved_utc": now_utc()})
        except OSError:
            pass


# ---------------------------------------------------------------- preparation (offline)

def inventory(pdf_dir):
    """``(pdfs, skipped)`` for the top level of a folder; hidden files are ignored.

    A broken link, an unreadable entry or one that disappears is skipped with a
    plain reason; the other files carry on.
    """
    pdf_dir = Path(pdf_dir)
    try:
        if not pdf_dir.is_dir():
            raise BatchError(f"--pdfs {pdf_dir} is not a folder.")
        entries = sorted(pdf_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise BatchError(f"--pdfs {pdf_dir} could not be read ({os_reason(exc)}).") from None
    pdfs, skipped = [], []
    for path in entries:
        name = display_name(path.name)
        if path.name.startswith("."):
            continue
        try:
            info = path.stat()                # follows links
        except OSError as exc:
            broken = False
            try:
                broken = path.is_symlink()
            except OSError:
                pass
            skipped.append({"name": name, "reason": "broken link" if broken and getattr(exc, "errno", None)
                            in (errno.ENOENT, errno.ENOTDIR) else f"could not be read ({os_reason(exc)})"})
            continue
        if stat.S_ISDIR(info.st_mode):
            skipped.append({"name": name + "/", "reason": "subfolder (not searched)"})
        elif not stat.S_ISREG(info.st_mode):
            skipped.append({"name": name, "reason": "not a regular file"})
        elif path.suffix.lower() != ".pdf":
            skipped.append({"name": name, "reason": "not a PDF"})
        elif info.st_size == 0:
            skipped.append({"name": name, "reason": "empty file"})
        else:
            pdfs.append(path)
    return pdfs, skipped


def _read_pdf(path):
    """``(sha256, bytes)`` of the file as read now."""
    h, size = hashlib.sha256(), 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _text_bytes(blocks):
    return sum(len(b["text"].encode("utf-8")) for b in blocks
               if isinstance(b, dict) and isinstance(b.get("text"), str))


def cited_ids(blocks):
    """What an answer may cite: each sent block's anchor (the ``<a id>`` the model sees) or its id."""
    return {str(b[k]) for b in blocks for k in ("anchor", "id") if b.get(k) is not None}


def jev_prices():
    from . import route
    rate = getattr(route, "JEV_INPUT_USD_PER_MILLION", None)
    return None if rate is None else {"input_per_million": rate, "output_per_million": 0, "basis": "catalog_rate"}


def _parser_identity(parse):
    """``(parse function, parser id, expected document format)`` for the cache."""
    from . import route
    if parse is None:
        return route.parse_pdf, route.PARSER_VERSION, route.DOCUMENT_FORMAT
    name = f"{getattr(parse, '__module__', '')}.{getattr(parse, '__qualname__', type(parse).__name__)}"
    return parse, "custom-" + name, None


def _parse_record(document, path):
    """What a reviewer needs to know about how well the paper was read."""
    parser = document.get("parser") if isinstance(document.get("parser"), dict) else {}
    status = parser.get("status")
    missing = document.get("missing_pages")
    missing = sorted({n for n in missing if type(n) is int and n > 0}) if isinstance(missing, list) else []
    return {"parser_status": status if isinstance(status, str) else "unknown",
            "parse_warnings": sanitize_warnings(document.get("warnings"),
                                                (str(path.resolve()), str(path), str(path.parent), path.name)),
            "missing_pages": missing}


def prepare(review, *, pdf_dir, root=None, cache_dir=None, review_dir=None, parse=None, out=print):
    """Parse the folder's PDFs locally and write a new, frozen batch. No model is called.

    One unreadable, vanishing or unparseable input is skipped with its reason; the
    rest carry on. ``parse`` replaces the built-in parser (tests); its parses are
    cached under their own identity.
    """
    parse, parser_id, document_format = _parser_identity(parse)
    root = Path(root) if root else default_root()
    cache = Cache(cache_dir or root / "cache", parser_id=parser_id, document_format=document_format)
    pdfs, skipped = inventory(pdf_dir)
    if not pdfs:
        detail = ("; skipped: " + "; ".join(f"{s['name']}: {s['reason']}" for s in skipped)) if skipped else ""
        raise BatchError(f"No readable PDF files found in {Path(pdf_dir)}{detail}.")
    batch_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    batch_dir = (root / "batches" / batch_id).resolve()
    seen, papers = {}, []
    for path in pdfs:
        name = display_name(path.name)
        try:
            sha, size = _read_pdf(path)
        except OSError as exc:
            skipped.append({"name": name, "reason": f"could not be read ({os_reason(exc)})"})
            continue
        if sha in seen:
            skipped.append({"name": name, "reason": f"same file content as {seen[sha]} in this folder"})
            continue
        document = cache.document(sha)
        if document is None:
            out(f"Parsing {name} locally ...")
            try:
                document = parse(path)
            except OSError as exc:
                skipped.append({"name": name, "reason": f"could not be read ({os_reason(exc)})"})
                continue
            except Exception as exc:   # noqa: BLE001 - one bad PDF must not stop the others
                skipped.append({"name": name, "reason": f"could not be parsed ({type(exc).__name__})"})
                continue
            if not isinstance(document, dict) or not isinstance(document.get("blocks"), list):
                skipped.append({"name": name, "reason": "the parser returned no text blocks"})
                continue
            if document_format is not None and document.get("doc_id") not in (None, sha):
                skipped.append({"name": name, "reason": "the file changed while it was being read"})
                continue
            cache.put_document(sha, document)
        if not _text_bytes(document["blocks"]):
            skipped.append({"name": name, "reason": "no text found in the PDF"})
            continue
        seen[sha] = name
        paper = {"id": f"p{len(papers) + 1:03d}", "name": name, "pdf_sha256": sha,
                 "bytes": size, "document_sha256": digest(document),
                 "text_bytes": _text_bytes(document["blocks"]), **_parse_record(document, path)}
        write_json(batch_dir / "papers" / paper["id"] / "document.json", document)
        papers.append(paper)
    if not papers:
        raise BatchError("None of the PDFs could be used: " + "; ".join(
            f"{s['name']}: {s['reason']}" for s in skipped))
    sections = [{"key": s["key"], "dir": _dir_name(s["key"], i)} for i, s in enumerate(review["sections"], 1)]
    record = {"version": VERSION, "batch_id": batch_id, "created_utc": now_utc(),
              "review": deepcopy(review), "review_sha256": digest(review),
              "review_source": str(Path(review_dir).resolve()) if review_dir else None,
              "pdf_folder": str(Path(pdf_dir).resolve()), "columns": columns_for(review),
              "sections": sections, "papers": papers, "skipped": skipped}
    write_json(batch_dir / "batch.json", _seal(record))
    _event(batch_dir, "prepared", papers=len(papers), skipped=len(skipped))
    use_cached_scores(batch_dir, cache)
    return batch_dir


def _jev_body(document, section):
    from . import route
    return route.jev_request(document, section)


def use_cached_scores(batch_dir, cache):
    """Fill in Jev scores already in the shared cache for sections that still need them. Offline."""
    from . import route
    record = load_batch(batch_dir)
    review = record["review"]
    if review["routing"]["mode"] != "jev":
        return 0
    found = 0
    for paper in record["papers"]:
        document = None
        for entry, section in zip(record["sections"], review["sections"]):
            sdir = section_dir(batch_dir, paper, entry)
            if (sdir / "scores.json").is_file() or _state(sdir)["state"] == "done":
                continue
            document = document or read_json(Path(batch_dir) / "papers" / paper["id"] / "document.json")
            try:
                body = _jev_body(document, section)
            except ValueError:
                continue                      # reported when the section runs
            key = cache.jev_key(route.JEV_ENDPOINT, body)
            scores = cache.scores(key)
            if scores is not None:
                write_json(sdir / "jev.request.json", body)
                write_json(sdir / "scores.json", {"source": "cache", "cache_key": key, "scores": scores})
                found += 1
    return found


# ---------------------------------------------------------------- plan and estimate (offline)

def _state(sdir):
    return read_json(Path(sdir) / "state.json", None) or {"state": "pending"}


def _todo(state, resend_uncertain):
    """Whether a section is sent this run: pending, a failure that may clear up, or uncertain on request."""
    if state["state"] == "failed":
        return not state.get("terminal")
    return state["state"] == "pending" or (resend_uncertain and state["state"] == "uncertain")


def budget_body_for(body):
    """The low-effort retry for an answer that hit the output limit, or None when effort is already low."""
    effort = (body.get("reasoning") or {}).get("effort")
    if effort and effort not in ("low", "minimal", "none"):
        return {**body, "reasoning": {**body["reasoning"], "effort": "low"}}
    return None


def attempt_caps(review):
    """The most attempts one logical call may make in one run, each of which could be charged.

    Extraction: the first attempt, up to ``MAX_TRANSPORT_RETRIES`` safe retries, one
    low-effort retry when the output limit is hit (only if reasoning effort is above
    low) and one repeat of an unreadable answer. Jev: first, retries and one repeat.
    """
    effort = (review["provider"].get("reasoning_effort") or "").lower()
    budget = 1 if effort and effort not in ("low", "minimal", "none") else 0
    return {"extraction": 1 + MAX_TRANSPORT_RETRIES + budget + 1, "jev": 1 + MAX_TRANSPORT_RETRIES + 1,
            "extraction_parts": {"first": 1, "transport_retries": MAX_TRANSPORT_RETRIES,
                                 "low_effort_retry": budget, "repair": 1},
            "jev_parts": {"first": 1, "transport_retries": MAX_TRANSPORT_RETRIES, "repair": 1}}


def _request_size(body):
    """``(text characters, images)`` of an extraction body; image data is not text."""
    images = 0

    def strip(value):
        nonlocal images
        if isinstance(value, dict):
            if value.get("type") == "input_image":
                images += 1
                return {"type": "input_image"}
            return {k: strip(v) for k, v in value.items()}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value
    text = json.dumps(strip(body), ensure_ascii=False, separators=(",", ":"))
    return len(text), images


def _usd(tokens, rate):
    return None if rate is None else tokens * float(rate) / 1e6


def plan(batch_dir, *, resend_uncertain=False):
    """What running (or resuming) would send, to whom, the attempt caps and a cost estimate. No calls.

    Sections that cannot be sent under the frozen settings (a paper too long for
    Jev, no Jev definition) are named in ``not_sendable`` and left out of every
    count and estimate. Sections that already failed terminally are listed in
    ``terminal`` and not sent again.
    """
    from . import prompts, route  # noqa: F401
    record = load_batch(batch_dir)
    review = record["review"]
    p = review["provider"]
    jev_mode = review["routing"]["mode"] == "jev"
    caps = attempt_caps(review)
    max_out = int(p["max_output_tokens"])
    extraction_calls, jev_calls, jev_cached = 0, 0, 0
    input_tokens, jev_tokens, images, worst_input = 0, 0, 0, 0
    uncertain, not_sendable, terminal = [], [], []
    for paper in record["papers"]:
        document = None
        for entry, section in zip(record["sections"], review["sections"]):
            sdir = section_dir(batch_dir, paper, entry)
            state = _state(sdir)
            label = f"{paper['name']} / {section['key']}"
            if state["state"] == "uncertain":
                uncertain.append(label)
            if state["state"] == "failed" and state.get("terminal"):
                terminal.append({"name": label, "reason": state.get("cause") or "failed"})
            if not _todo(state, resend_uncertain):
                continue
            if document is None:
                document = read_json(Path(batch_dir) / "papers" / paper["id"] / "document.json")
            scores = (read_json(sdir / "scores.json") or {}).get("scores") if jev_mode else None
            if jev_mode and scores is None:
                try:
                    jev_body = _jev_body(document, section)
                except ValueError as exc:        # e.g. too long for Jev even in long-context mode
                    not_sendable.append({"name": label, "reason": str(exc), "paper": paper["id"],
                                         "section": section["key"], "stage": "selecting passages"})
                    continue
                jev_calls += 1
                jev_tokens += len(json.dumps(jev_body, ensure_ascii=False,
                                             separators=(",", ":"))) // CHARS_PER_TOKEN_ESTIMATE
                blocks, selection = document["blocks"], None   # not selected yet: assume the whole paper
            else:
                if jev_mode:
                    jev_cached += 1
                try:
                    selection = route.explain_selection(document, section, review["routing"], scores)
                except ValueError as exc:
                    not_sendable.append({"name": label, "reason": f"passages could not be selected: {exc}",
                                         "paper": paper["id"], "section": section["key"],
                                         "stage": "selecting passages"})
                    continue
                chosen = set(selection["selected_ids"])
                blocks = [b for b in document["blocks"] if b["id"] in chosen]
                if not blocks:
                    not_sendable.append({"name": label, "reason": "no passages were selected", "paper": paper["id"],
                                         "section": section["key"], "stage": "selecting passages"})
                    continue
            chars, pictures = _request_size(extraction_request(review, section, blocks, selection))
            extraction_calls += 1
            images += pictures
            tokens = chars // CHARS_PER_TOKEN_ESTIMATE + REQUEST_OVERHEAD_TOKENS
            input_tokens += tokens
            worst_input += tokens * caps["extraction"]
    rate_in, rate_out = p.get("input_per_million"), p.get("output_per_million")
    priced = rate_in is not None and rate_out is not None
    out_nominal = extraction_calls * max_out
    out_worst = extraction_calls * caps["extraction"] * max_out
    usd = (_usd(input_tokens, rate_in) + _usd(out_nominal, rate_out)) if priced else None
    usd_worst = (_usd(worst_input, rate_in) + _usd(out_worst, rate_out)) if priced else None
    jev_rate = (jev_prices() or {}).get("input_per_million")
    jev_usd = _usd(jev_tokens, jev_rate) if jev_calls else None
    jev_usd_worst = _usd(jev_tokens * caps["jev"], jev_rate) if jev_calls else None
    services = []
    if extraction_calls:
        services.append({"service": "extraction", "host": urlsplit(p["endpoint"]).netloc, "model": p["model"],
                         "key_env": p["key_env"], "calls": extraction_calls,
                         "max_attempts": extraction_calls * caps["extraction"],
                         "receives": "the full parsed paper" if not jev_mode else "the selected passages"})
    if jev_calls:
        services.append({"service": "Jev (Vercel AI Gateway)", "host": urlsplit(route.JEV_ENDPOINT).netloc,
                         "key_env": provider.JEV_KEY_ENV, "calls": jev_calls,
                         "max_attempts": jev_calls * caps["jev"],
                         "receives": "every parsed text block of the paper"})
    return {"batch": str(Path(batch_dir)), "papers": len(record["papers"]), "skipped": record["skipped"],
            "mode": review["routing"]["mode"], "extraction_calls": extraction_calls, "jev_calls": jev_calls,
            "jev_reused": jev_cached, "uncertain": uncertain, "not_sendable": not_sendable, "terminal": terminal,
            "services": services, "attempt_caps": caps,
            "estimate": {
                "basis": "configured prices" if priced else "unpriced",
                "chars_per_token": CHARS_PER_TOKEN_ESTIMATE,
                "input_tokens_estimate": input_tokens,
                "output_tokens_cap": out_nominal, "output_tokens_cap_all_attempts": out_worst,
                "extraction_usd_estimate": usd, "extraction_usd_estimate_all_attempts": usd_worst,
                "images": images,
                "jev_input_tokens_estimate": jev_tokens,
                "jev_usd_estimate": jev_usd, "jev_usd_estimate_all_attempts": jev_usd_worst,
                "jev": (None if not jev_calls else "unpriced" if jev_rate is None
                        else "dated catalog input rate; the gateway's reported charge is recorded once known")}}


def mark_not_sendable(batch_dir, items):
    """Record the plan's not-sendable sections as terminal failures, so the workbook says why. Offline."""
    record = load_batch(batch_dir)
    papers = {p["id"]: p for p in record["papers"]}
    entries = {e["key"]: e for e in record["sections"]}
    with batch_lock(batch_dir):
        for item in items:
            sdir = section_dir(batch_dir, papers[item["paper"]], entries[item["section"]])
            if _state(sdir)["state"] in ("pending", "failed"):
                _set_state(sdir, "failed", stage=item.get("stage"), cause=item["reason"], terminal=True,
                           remedy=provider.NEW_RUN)


# ---------------------------------------------------------------- events and locking

_EVENT_LOCK = threading.Lock()


def _event(batch_dir, event, **details):
    line = json.dumps({"utc": now_utc(), "event": event, **details}, ensure_ascii=True)
    with _EVENT_LOCK, open(Path(batch_dir) / "events.jsonl", "a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def events(batch_dir):
    path = Path(batch_dir) / "events.jsonl"
    rows = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue          # a line cut short by a crash
    return rows


def _lock_file(handle):
    """Take an exclusive, non-blocking lock; False when another process holds it."""
    if fcntl is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            return False
        return True
    if msvcrt is not None:                              # pragma: no cover - Windows
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    raise BatchError("This system offers no file locking, so a batch cannot be run safely here. "
                     "Supported systems: macOS, Linux and Windows.")


def _unlock_file(handle):
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
    elif msvcrt is not None:                            # pragma: no cover - Windows
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def batch_lock(batch_dir):
    """One process runs a batch at a time; the OS releases the lock if that process dies."""
    with open(Path(batch_dir) / ".lock", "a+b") as handle:
        if not _lock_file(handle):
            raise BatchError(f"{batch_dir} is being run by another process.")
        try:
            yield
        finally:
            _unlock_file(handle)


# ---------------------------------------------------------------- recovery (offline)

_STAGE = {"jev.": "selecting passages", "": "extracting answers"}


def _settle_section(batch_dir, sdir, prices):
    """Settle this section's attempts left ``sending``; the stage of a lost one, else None."""
    lost = None
    for prefix in ("jev.", ""):
        path = sdir / f"{prefix}attempts.json"
        try:
            attempts = read_json(path, [])
        except ValueError:
            continue
        changed = False
        for attempt in attempts:
            if attempt.get("status") != "sending":
                continue
            response = sdir / f"{prefix}response-{attempt['n']}.json"
            if response.is_file():
                try:
                    cost = provider.call_cost(read_json(response), jev_prices() if prefix else prices)
                except ValueError:
                    cost = {"usd": None, "basis": "unpriced"}
                attempt.update(status="received", recovered=True, cost=cost)
            else:
                attempt.update(status="uncertain", outcome="interrupted", recovered=True,
                               cost={"usd": None, "basis": "possibly charged"})
                lost = _STAGE[prefix]
            changed = True
        if changed:
            write_json(path, attempts)
    return lost


def recover(batch_dir):
    """Settle attempts left ``sending`` by a stopped process. Returns the sections marked uncertain.

    An attempt whose response was saved is kept as received. One with no saved response
    may have been charged, so its section is marked uncertain, at the stage (Jev or
    extraction) where it was lost, and is not sent again unless the researcher asks.
    """
    record = load_batch(batch_dir)
    p = record["review"]["provider"]
    prices = {k: p.get(k) for k in ("input_per_million", "output_per_million")}
    flagged = []
    for paper in record["papers"]:
        for entry in record["sections"]:
            sdir = section_dir(batch_dir, paper, entry)
            stage = _settle_section(batch_dir, sdir, prices)
            if stage and _state(sdir)["state"] != "done":
                flagged.append((paper["name"], entry["key"]))
                _set_state(sdir, "uncertain", stage=stage,
                           cause="interrupted after sending; the call may have been charged")
    return flagged


# ---------------------------------------------------------------- execution

def _set_state(sdir, state, *, stage=None, cause=None, **extra):
    write_json(Path(sdir) / "state.json", {"state": state, "stage": stage, "cause": cause,
                                           "updated_utc": now_utc(), **extra})


class _Problem(tuple):
    """``(state, cause)`` plus whether the failure is terminal under these settings."""

    def __new__(cls, state, cause, terminal=False):
        value = super().__new__(cls, (state, cause))
        value.terminal = terminal
        return value


class _Run:
    def __init__(self, batch_dir, record, http, keys, *, resend_uncertain, sleep, out, cache):
        self.batch_dir, self.record, self.http, self.keys = Path(batch_dir), record, http, keys
        self.review = record["review"]
        self.resend_uncertain, self.sleep, self.out, self.cache = resend_uncertain, sleep, out, cache
        self.pass_no = 1 + sum(e.get("event") == "session_start" for e in events(batch_dir))
        self.caps = attempt_caps(self.review)
        self.stop_cause = None
        self.stop_remedy = None
        self._stopped = threading.Event()
        self._stop_lock = threading.Lock()

    def stop(self, cause, remedy=provider.RESUME):
        with self._stop_lock:
            if self.stop_cause is None:
                self.stop_cause, self.stop_remedy = cause, remedy
                self._stopped.set()
                _event(self.batch_dir, "batch_stopped", cause=cause, remedy=remedy)
                self.out(f"Stopping the batch: {cause}. No new calls will be sent.")

    def wait(self, seconds):
        """Wait before a retry; a batch stop ends the wait at once. No busy loop.

        With the real clock this blocks on the stop event; an injected ``sleep`` (tests)
        is called once with the whole delay.
        """
        if seconds <= 0 or self._stopped.is_set():
            return
        if self.sleep is time.sleep:
            self._stopped.wait(seconds)
        else:
            self.sleep(seconds)

    # One logical call with its attempts. ``judge(raw)`` returns ok, budget, refused or unreadable.
    def call(self, sdir, prefix, url, body, key, prices, judge, budget_body=None, *, service="extraction"):
        path = sdir / f"{prefix}attempts.json"
        attempts = read_json(path, [])
        mine = [a for a in attempts if a.get("pass") == self.pass_no]
        retries = sum(a.get("purpose") == "retry" for a in mine)
        used = {a.get("purpose") for a in mine}
        sent = len(mine)
        cap = self.caps["jev" if prefix else "extraction"]
        purpose = "first"
        last = attempts[-1] if attempts else None
        # A response saved before the process stopped is used, not bought again.
        pending = last if last and last.get("status") == "received" and (
            not last.get("settled") or last.get("verdict") == "ok") else None
        while True:
            if pending is None:
                if self.stop_cause:
                    return None, _Problem("pending", f"batch stopped: {self.stop_cause}")
                if not key:
                    return None, _Problem("pending", "no key was supplied for this service")
                if sent >= cap:            # never reached by the loop below; a guard on the shown cap
                    return None, _Problem("failed", f"the attempt cap for this call ({cap}) was reached")
                send = budget_body if purpose == "budget" and budget_body is not None else body
                attempt = {"n": len(attempts) + 1, "pass": self.pass_no, "purpose": purpose, "status": "sending",
                           "started_utc": now_utc(), "request_sha256": digest(send)}
                attempts.append(attempt)
                write_json(path, attempts)
                sent += 1
                outcome = self.http.post(url, send, key)
                attempt.update(outcome.record())
                if outcome.kind == "received":
                    if outcome.body is not None:
                        write_json(sdir / f"{prefix}response-{attempt['n']}.json", outcome.body)
                    attempt.update(status="received", unreadable_body=outcome.unreadable,
                                   cost=provider.call_cost(outcome.body, prices),
                                   returned_model=(outcome.body or {}).get("model"))
                    write_json(path, attempts)
                    pending = attempt
                elif outcome.kind == "uncertain":
                    attempt.update(status="uncertain", cost={"usd": None, "basis": "possibly charged"})
                    write_json(path, attempts)
                    return None, _Problem("uncertain", "the connection failed after sending began; "
                                          "the call may have been charged")
                else:
                    attempt["status"] = outcome.kind
                    write_json(path, attempts)
                    stop = provider.stop_cause(outcome)
                    if stop:
                        cause, remedy = stop
                        status = f" (HTTP {outcome.http_status})" if outcome.http_status else ""
                        self.stop(f"{service} {cause}{status}", remedy)
                        return None, _Problem("pending", f"batch stopped: {self.stop_cause}")
                    terminal = provider.terminal_cause(outcome)
                    if terminal:
                        status = f" (HTTP {outcome.http_status})" if outcome.http_status else ""
                        charged = "; nothing was sent" if outcome.kind == "not_sent" else ""
                        return None, _Problem("failed", terminal + status + charged, terminal=True)
                    delay = outcome.retry_after_s if outcome.retry_after_s is not None else 2.0 * 2 ** retries
                    if provider.retryable(outcome) and retries < MAX_TRANSPORT_RETRIES and delay <= MAX_RETRY_WAIT_S:
                        retries += 1
                        purpose = "retry"
                        self.wait(delay)
                        continue
                    if provider.retryable(outcome) and delay > MAX_RETRY_WAIT_S:
                        return None, _Problem("failed", f"rate limited (HTTP {outcome.http_status}); the provider "
                                              f"asked to wait {delay:.0f} s, longer than {MAX_RETRY_WAIT_S:.0f} s")
                    tried = f" after {retries + 1} attempts" if retries else ""
                    if outcome.kind == "not_sent":
                        return None, _Problem("failed", f"connection failure ({outcome.error_type}){tried}; "
                                              "nothing was charged")
                    label = "rate limited" if outcome.http_status == 429 else (
                        "service unavailable" if outcome.http_status >= 500 else "request rejected")
                    return None, _Problem("failed", f"{label} (HTTP {outcome.http_status}){tried}")
            try:
                raw = read_json(sdir / f"{prefix}response-{pending['n']}.json") \
                    if not pending.get("unreadable_body") else None
            except (OSError, ValueError, RecursionError):
                raw = None
            verdict = judge(raw) if raw is not None else "unreadable"
            pending["settled"] = True
            pending["verdict"] = verdict
            write_json(path, attempts)
            if verdict == "budget" and "budget" not in used and budget_body is not None:
                used.add("budget")
                purpose, pending = "budget", None
                continue
            if verdict == "unreadable" and "repair" not in used:
                used.add("repair")
                purpose, pending = "repair", None
                continue
            return (raw, pending["n"]), None

    def _fail(self, sdir, label, stage, problem):
        terminal = getattr(problem, "terminal", False)
        extra = {"terminal": True, "remedy": provider.NEW_RUN} if terminal else {}
        _set_state(sdir, problem[0], stage=stage, cause=problem[1], **extra, **{"pass": self.pass_no})
        self.out(f"[{label}] {problem[0]}: {problem[1]}")

    def run_section(self, paper, entry, section):
        from . import route
        sdir = section_dir(self.batch_dir, paper, entry)
        sdir.mkdir(parents=True, exist_ok=True)
        state = _state(sdir)
        if not _todo(state, self.resend_uncertain) or self.stop_cause:
            return
        label = f"{paper['name']} / {section['key']}"
        document = read_json(self.batch_dir / "papers" / paper["id"] / "document.json")
        if digest(document) != paper["document_sha256"]:
            raise BatchError(f"The saved parse of {paper['name']} was changed; the batch can no longer be trusted.")
        routing = self.review["routing"]
        scores = None
        if routing["mode"] == "jev":
            saved = read_json(sdir / "scores.json")
            if saved is not None:
                scores = saved["scores"]
            else:
                try:
                    body = _jev_body(document, section)
                except ValueError as exc:     # the router's own message, e.g. a paper too long for Jev
                    self._fail(sdir, label, "selecting passages", _Problem("failed", str(exc), terminal=True))
                    return
                write_json(sdir / "jev.request.json", body)
                key = self.cache.jev_key(route.JEV_ENDPOINT, body)
                scores = self.cache.scores(key)
                source = "cache"
                if scores is None:
                    def judge(raw):
                        try:
                            route.decode_scores(raw, document)
                            return "ok"
                        except (ValueError, KeyError, TypeError):
                            return "unreadable"
                    got, problem = self.call(sdir, "jev.", route.JEV_ENDPOINT, body, self.keys.get("jev"),
                                             jev_prices(), judge, service="Jev")
                    if problem:
                        self._fail(sdir, label, "selecting passages", problem)
                        return
                    try:
                        scores = route.decode_scores(got[0], document)
                    except (ValueError, KeyError, TypeError):
                        self._fail(sdir, label, "selecting passages",
                                   _Problem("failed", "the passage scores could not be read"))
                        return
                    source = "call"
                    self.cache.put_scores(key, scores)
                write_json(sdir / "scores.json", {"source": source, "cache_key": key, "scores": scores})
        # Route resolves the review-wide pins (true/false or a list of section keys) itself.
        try:
            explained = route.explain_selection(document, section, routing, scores)
        except ValueError as exc:      # e.g. saved scores that do not belong to this paper
            self._fail(sdir, label, "selecting passages",
                       _Problem("failed", f"passages could not be selected: {exc}", terminal=True))
            return
        chosen = set(explained["selected_ids"])
        blocks = [b for b in document["blocks"] if b["id"] in chosen]
        if not blocks:
            self._fail(sdir, label, "selecting passages", _Problem("failed", "no passages were selected", terminal=True))
            return
        ids = sorted(cited_ids(blocks))
        body = extraction_request(self.review, section, blocks, explained)
        write_json(sdir / "selection.json", {
            "block_ids": [b["id"] for b in blocks], "selection_mode": explained.get("mode"),
            "reasons": explained.get("reasons"), "sent_bytes": explained.get("selected_bytes"),
            "paper_bytes": explained.get("document_bytes"),
            "share": round(explained["share_sent"], 4) if explained.get("share_sent") is not None else None,
            **figure_record(blocks, body)})
        write_json(sdir / "request.json", body)
        budget_body = budget_body_for(body)
        p = self.review["provider"]

        def judge(raw):
            state = answers.read_answer(raw, section, ids)["state"]
            if state in ("complete", "partial"):
                return "ok"
            return state if state in ("budget", "refused") else "unreadable"
        got, problem = self.call(sdir, "", p["endpoint"], body, self.keys.get("extraction"),
                                 {k: p.get(k) for k in ("input_per_million", "output_per_million")}, judge, budget_body)
        if problem:
            self._fail(sdir, label, "extracting answers", problem)
            return
        raw, number = got
        answer = answers.read_answer(raw, section, ids)
        write_json(sdir / "answer.json", {**answer, "response": f"response-{number}.json", "sent_block_ids": ids})
        if answer["state"] in ("complete", "partial"):
            _set_state(sdir, "done", stage=None, cause=None, answer=answer["state"], **{"pass": self.pass_no})
            self.out(f"[{label}] done ({answer['state']})")
        elif answer["state"] == "refused":
            # A readable refusal is the model's answer: kept as such and never sent again.
            self._fail(sdir, label, "reading the answer", _Problem("failed", "the model refused", terminal=True))
        elif answer["state"] == "budget":
            low = "" if budget_body is None else " even at low reasoning effort"
            self._fail(sdir, label, "reading the answer", _Problem(
                "failed", f"the output limit was reached{low}; raise max_output_tokens in a new run", terminal=True))
        else:
            self._fail(sdir, label, "reading the answer", _Problem("failed", "unreadable answer"))


def figure_record(blocks, body):
    """Which figure pixels this request really carries, for ``selection.json``.

    ``figures_sent`` / ``figures_not_sent`` hold the anchors of selected figure blocks
    whose image is / is not attached (past the request limits, or no image kept);
    ``images_sent`` counts the image parts in the request itself.
    """
    sent_urls = [part.get("image_url") for message in body.get("input", [])
                 if isinstance(message.get("content"), list)
                 for part in message["content"] if isinstance(part, dict) and part.get("type") == "input_image"]
    pool = list(sent_urls)
    sent, not_sent = [], []
    for block in sorted(blocks, key=lambda b: b.get("index", 0)):
        figure = block.get("figure")
        is_picture = figure is not None or block.get("kind") == "picture"
        if not is_picture:
            continue
        anchor = str(block.get("anchor") or block.get("id"))
        url = figure.get("data_url") if isinstance(figure, dict) else None
        if url is not None and url in pool:
            pool.remove(url)
            sent.append(anchor)
        else:
            not_sent.append(anchor)
    return {"images_sent": len(sent_urls), "figures_sent": sent, "figures_not_sent": not_sent,
            "figures_not_sent_count": len(not_sent)}


def extraction_request(review, section, blocks, selection=None):
    """The Responses body for one section: instructions, evidence and the strict answer schema.

    The system message is exactly ``prompts.instructions`` (what ``show-prompt`` prints). The
    user message opens with the engine's scope statement: full parsed paper or selected
    passages, and which figure images are or are not attached. ``selection`` is the
    :func:`route.explain_selection` result when the caller has it; it adds the share of the
    paper sent. ``store`` is always false: the request asks the provider not to keep it, and
    the provider's own policy governs what it retains.
    """
    from . import prompts, route
    p = review["provider"]
    attached, left_out = route.request_figures(blocks)
    over_limit = sum(1 for f in left_out if f.get("data_url"))
    no_image = len(left_out) - over_limit + sum(1 for b in blocks if b.get("kind") == "picture" and not b.get("figure"))
    if selection is not None:
        full = selection.get("selected_bytes") == selection.get("document_bytes")
        share = selection.get("share_sent")
    else:
        full, share = review["routing"]["mode"] == "whole", None
    scope = prompts.evidence_scope(full_paper=full, passages=len(blocks), share=None if full else share,
                                   figures_attached=len(attached), figures_over_limit=over_limit,
                                   figures_without_image=no_image)
    body = {"model": p["model"],
            "store": False,
            "input": [{"role": "system", "content": prompts.instructions(review, section)},
                      {"role": "user", "content": route.evidence_input(blocks, before=scope)}],
            "text": {"format": {"type": "json_schema", "name": "answers_" + re.sub(r"[^A-Za-z0-9_-]", "_", section["key"])[:50],
                                "strict": True, "schema": prompts.response_schema(section)}},
            "max_output_tokens": int(p["max_output_tokens"])}
    if p.get("reasoning_effort"):
        body["reasoning"] = {"effort": p["reasoning_effort"]}
    return body


def execute(batch_dir, *, http, keys, resend_uncertain=False, cache_dir=None, sleep=time.sleep, out=print):
    """Run every section still to do. ``keys`` maps extraction/jev to key values (never saved).

    Returns ``stop_cause`` and ``stop_remedy`` (``resume`` or ``new_run``) when the batch stopped.
    """
    batch_dir = Path(batch_dir)
    with batch_lock(batch_dir):
        record = load_batch(batch_dir)
        recover(batch_dir)
        cache = Cache(cache_dir or default_root() / "cache")
        run = _Run(batch_dir, record, http, keys, resend_uncertain=resend_uncertain, sleep=sleep, out=out, cache=cache)
        started, clock = now_utc(), time.monotonic()
        _event(batch_dir, "session_start", **{"pass": run.pass_no})
        jobs = [(paper, entry, section) for paper in record["papers"]
                for entry, section in zip(record["sections"], record["review"]["sections"])]
        errors = []
        p = record["review"]["provider"]
        prices = {k: p.get(k) for k in ("input_per_million", "output_per_million")}

        def work(job):
            try:
                run.run_section(*job)
            except BatchError as exc:
                errors.append(str(exc))
                run.stop("a saved batch file was changed")
            except Exception as exc:   # noqa: BLE001 - a local fault fails this section only
                sdir = section_dir(batch_dir, job[0], job[1])
                label = f"{job[0]['name']} / {job[2]['key']}"
                try:
                    stage = _settle_section(batch_dir, sdir, prices)
                    if stage:      # a call had begun: it may have been charged
                        _set_state(sdir, "uncertain", stage=stage, cause="a local error after sending began "
                                   f"({type(exc).__name__}); the call may have been charged", **{"pass": run.pass_no})
                        out(f"[{label}] uncertain: local error after sending ({type(exc).__name__})")
                        return
                    _set_state(sdir, "failed", stage="local processing",
                               cause=f"local error ({type(exc).__name__})", **{"pass": run.pass_no})
                except Exception:  # noqa: BLE001 - the folder itself is unwritable; say so and go on
                    pass
                out(f"[{label}] failed: local error ({type(exc).__name__})")
        workers = max(1, int(record["review"].get("workers") or 1))
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(work, jobs))
        finally:
            _event(batch_dir, "session_end", **{"pass": run.pass_no, "started_utc": started,
                                                "elapsed_s": round(time.monotonic() - clock, 3),
                                                "stop_cause": run.stop_cause, "stop_remedy": run.stop_remedy})
        if errors:
            raise BatchError(errors[0])
        return {"stop_cause": run.stop_cause, "stop_remedy": run.stop_remedy, "pass": run.pass_no}


def section_states(batch_dir, record=None):
    record = record or load_batch(batch_dir)
    return {(paper["id"], entry["key"]): _state(section_dir(batch_dir, paper, entry))
            for paper in record["papers"] for entry in record["sections"]}
