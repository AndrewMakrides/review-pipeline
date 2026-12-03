"""Shared offline fixtures for the batch and CLI tests: a fictional review, fictional
parsed papers and a mock HTTP provider. No network, no real keys, no real papers."""
import hashlib
import json
import re
import threading
import time
from pathlib import Path

import httpx

from review_pipeline import route

ENDPOINT = "https://llm.example.test/v1/responses"
MODEL = "example-model-1"
KEY_ENV = "EXAMPLE_LLM_KEY"
DUMMY_KEY = "sk-dummy-extraction-0123456789"
DUMMY_JEV_KEY = "vck-dummy-gateway-9876543210"
ANCHOR = re.compile(r'<a id="([^"]+)"></a>')

STUDY_DESIGN = '''title = "Study design"
about = "Passages describing the schools, region and pupil counts."
rules = "Describe this study only."

[[fields]]
key = "setting"
heading = "Setting"
type = "text"
about = "Where the study took place."
rule = "Give the region and type of school."
when_missing = "N/R when the paper does not say."
max_words = 12
example = "Northland, rural primary schools"

[[fields]]
key = "enrollment"
heading = "Enrollment"
type = "number"
about = "Pupil counts at enrollment, completion or analysis."
rule = "Record the number enrolled before withdrawals."
'''

FOLLOW_UP = '''title = "Follow-up"
about = "Passages on what happened after tutoring ended."

[[fields]]
key = "retention_assessed"
heading = "Retention assessed?"
type = "yes_no"
about = "Whether outcomes were measured after the programme ended."
rule = "Yes when any outcome was measured after the programme ended."
example = true
'''

LATEST_FOLLOW_UP = '''
[[fields]]
key = "latest_follow_up_weeks"
heading = "Latest follow-up (weeks)"
type = "number"
about = "Timing of follow-up assessments."
rule = "Use the latest reported follow-up, in weeks."
'''


def write_review(root, *, mode="whole", workers=2, reasoning="medium", prices=None, endpoint=ENDPOINT,
                 model=MODEL, follow_up_extra="", study_design=STUDY_DESIGN, threshold=0.5, extra_review=""):
    root = Path(root)
    (root / "sections").mkdir(parents=True, exist_ok=True)
    price_lines = "" if prices is None else (f"input_per_million = {prices[0]}\noutput_per_million = {prices[1]}\n")
    effort = f'reasoning_effort = "{reasoning}"\n' if reasoning else ""
    (root / "review.toml").write_text(f'''topic = "Peer tutoring for primary-school pupils (fictional test review)."
sections = ["study_design", "follow_up"]
workers = {workers}
{extra_review}
[provider]
endpoint = "{endpoint}"
model = "{model}"
key_env = "{KEY_ENV}"
{effort}max_output_tokens = 4000
{price_lines}
[routing]
mode = "{mode}"
threshold = {threshold}
first_page = ["study_design"]
figures = []
fallback_threshold = 0.2
minimum_bytes = 0
''')
    (root / "shared_rules.md").write_text("Report what the paper states.\n")
    (root / "sections" / "study_design.toml").write_text(study_design)
    (root / "sections" / "follow_up.toml").write_text(FOLLOW_UP + follow_up_extra)
    return root


def make_document(seed):
    """A small fictional paper as route expects it; block anchors depend on the content only."""
    rows = [("title", 1, 1, f"# Peer tutoring trial {seed}"),
            ("text", 1, None, f"Fictional journal {seed}"),
            ("section_header", 2, 2, "## Methods"),
            ("text", 2, None, f"We enrolled 120 pupils in Northland primary schools ({seed})."),
            ("section_header", 2, 2, "## Results"),
            ("text", 2, None, "Reading scores were measured again 12 weeks after tutoring ended.")]
    blocks, headings = [], []
    for index, (kind, page, level, body) in enumerate(rows):
        anchor = "source-" + hashlib.sha256(f"{seed}-{index}".encode()).hexdigest()[:20]
        text = f'<a id="{anchor}"></a>\n\n{body}'
        block_id = f"block-{index + 1:03d}"
        if level:
            headings = [h for h in headings if h[1] < level] + [(block_id, level, body.lstrip("# "))]
        blocks.append({"id": block_id, "index": index, "anchor": anchor, "kind": kind, "text": text,
                       "page": page, "pages": [page], "level": level,
                       "heading_ids": [h[0] for h in headings],
                       "heading_instance": headings[-1][0] if headings else None,
                       "section": next((h[2] for h in reversed(headings) if h[1] > 1), "Publication front matter"),
                       "bibliography": False, "method_section": any(h[2] == "Methods" for h in headings),
                       "source_links": [], "bytes": len(text.encode()), "sha256": hashlib.sha256(text.encode()).hexdigest()})
    return {"format": "test-document", "doc_id": hashlib.sha256(seed.encode()).hexdigest(), "page_count": 2,
            "parser": {"name": "fake"}, "warnings": [], "blocks": blocks}


def fake_parse(path):
    data = Path(path).read_bytes()
    if b"BROKEN" in data:
        raise RuntimeError("fictional parser failure")
    return make_document(data.decode("latin-1").strip())


def write_pdfs(folder, names=("alpha", "beta")):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}.pdf").write_bytes(f"%PDF-1.4 fictional {name}".encode())
    return folder


def responses_envelope(body, fields, *, status="completed", text=None, model=None, cost=None, usage=None):
    output = [{"type": "reasoning", "id": "rs_test", "summary": []}]
    if text is None:
        text = json.dumps({"fields": fields})
    output.append({"type": "message", "id": "msg_test", "status": "completed", "role": "assistant",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]})
    raw = {"id": "resp_test", "object": "response", "created_at": 1764720000, "status": status,
           "model": model or body["model"], "output": output,
           "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
           "reasoning": {"effort": (body.get("reasoning") or {}).get("effort"), "summary": None},
           "text": body.get("text"), "max_output_tokens": body.get("max_output_tokens"),
           "usage": usage or {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens": 200, "output_tokens_details": {"reasoning_tokens": 50},
                              "total_tokens": 1200}}
    if cost is not None:
        raw["providerMetadata"] = {"gateway": {"cost": cost}}
    return raw


def default_fields(body):
    """A valid answer for whatever schema was sent, citing the first passage it was given."""
    schema = body["text"]["format"]["schema"]["properties"]["fields"]["properties"]
    text = "".join(part.get("text", "") for part in body["input"][1]["content"])
    anchors = ANCHOR.findall(text)[:1]
    fields = {}
    for key, spec in schema.items():
        kind = spec["properties"]["value"]["type"][0]
        value = {"string": "Northland, rural primary schools", "number": 120, "boolean": True}[kind]
        fields[key] = {"value": value, "status": "reported", "basis": "reported", "anchors": anchors, "note": ""}
    return fields


def jev_envelope(request, *, high=("enrolled",), cost="0.00012"):
    answers = {}
    for block in request["state"]["blocks"]:
        hit = any(word in block["text"] for word in high)
        answers[block["id"]] = {"type": "boolean", "probability": 0.9 if hit else 0.05}
    raw = {"model": route.JEV_MODEL, "answers": answers,
           "usage": {"inputTokens": 900, "outputTokens": 12}}
    if cost is not None:
        raw["providerMetadata"] = {"gateway": {"cost": cost, "generationId": "gen_test"}}
    return raw


class MockProvider:
    """An httpx transport playing the extraction endpoint and Jev. ``script`` overrides answers in order.

    Each script item is a callable ``(request_json) -> httpx.Response``, an exception instance
    to raise, or None for the default answer. Keyed by "extract" or "jev".
    """

    def __init__(self, delay=0.0):
        self.requests = []
        self.script = {"extract": [], "jev": []}
        self.fields = default_fields
        self.delay = delay
        self.in_flight = self.peak = 0
        self._lock = threading.Lock()

    def transport(self):
        return httpx.MockTransport(self.handle)

    def calls(self, kind=None):
        return [r for r in self.requests if kind is None or r["kind"] == kind]

    def handle(self, request):
        kind = "jev" if str(request.url) == route.JEV_ENDPOINT else "extract"
        body = json.loads(request.content)
        with self._lock:
            self.requests.append({"kind": kind, "url": str(request.url), "body": body,
                                  "authorization": request.headers.get("authorization")})
            step = self.script[kind].pop(0) if self.script[kind] else None
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            if isinstance(step, Exception):
                raise step
            if callable(step):
                return step(body)
            if kind == "jev":
                return httpx.Response(200, json=jev_envelope(body))
            return httpx.Response(200, json=responses_envelope(body, self.fields(body)))
        finally:
            with self._lock:
                self.in_flight -= 1


def all_text(folder):
    """Every file under a folder as text, for secret scans."""
    return "\n".join(p.read_bytes().decode("latin-1") for p in Path(folder).rglob("*") if p.is_file())
