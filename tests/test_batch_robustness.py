"""Offline regressions for failure handling, confirmation bounds, inputs, the parse cache and locking.

Mock HTTP and fictional papers only; nothing here reaches a network.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

from review_pipeline import batch, cli, config, delivery, provider, route
from batch_fixtures import (DUMMY_JEV_KEY, DUMMY_KEY, KEY_ENV, MockProvider, default_fields, fake_parse,
                            make_document, responses_envelope, write_pdfs, write_review)

KEYS = {"extraction": DUMMY_KEY, "jev": DUMMY_JEV_KEY}
ENV = {KEY_ENV: DUMMY_KEY, "AI_GATEWAY_API_KEY": DUMMY_JEV_KEY}
QUIET = lambda *_: None  # noqa: E731


def _prepare(tmp_path, *, mode="whole", pdfs=("alpha", "beta"), **review_kwargs):
    review_kwargs.setdefault("workers", 1)
    review = config.load_review(write_review(tmp_path / f"review-{mode}", mode=mode, **review_kwargs))
    return review, batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs", pdfs), root=tmp_path / "runs",
                                 parse=fake_parse, out=QUIET)


def _execute(batch_dir, mock, tmp_path, **kwargs):
    kwargs.setdefault("sleep", lambda s: None)
    return batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS,
                         cache_dir=tmp_path / "runs" / "cache", out=QUIET, **kwargs)


def _state(batch_dir, paper="p001", section="study_design"):
    return json.loads((batch_dir / "papers" / paper / section / "state.json").read_text())


def _attempts(batch_dir, paper="p001", section="study_design", prefix=""):
    path = batch_dir / "papers" / paper / section / f"{prefix}attempts.json"
    return json.loads(path.read_text()) if path.exists() else []


class Console:
    def __init__(self, answer="y"):
        self.lines, self.asked, self.answer = [], [], answer

    def out(self, *parts):
        self.lines.append(" ".join(str(p) for p in parts))

    def ask(self, prompt):
        self.asked.append(prompt)
        return self.answer

    @property
    def text(self):
        return "\n".join(self.lines)


def review_cmd(argv, *, mock=None, console=None, environ=ENV, parse=fake_parse):
    mock = mock or MockProvider()
    console = console or Console()
    code = cli.main(argv, transport=mock.transport(), environ=dict(environ), ask=console.ask, out=console.out,
                    sleep=lambda s: None, parse=parse)
    return code, mock, console


def status(http_code, **error):
    return lambda body: httpx.Response(http_code, json={"error": error} if error else {})


# ------------------------------------------------------------------ HTTP outcomes

def test_413_fails_only_that_section_and_is_not_resent_on_resume(tmp_path):
    _, batch_dir = _prepare(tmp_path)
    mock = MockProvider()
    mock.script["extract"] = [status(413)]
    result = _execute(batch_dir, mock, tmp_path)
    assert result["stop_cause"] is None
    assert len(mock.calls("extract")) == 4                       # the other three sections still ran
    state = _state(batch_dir)
    assert state["state"] == "failed" and state["terminal"] and "too large" in state["cause"]
    assert len(_attempts(batch_dir)) == 1                         # no retry of a 413
    others = [s for k, s in batch.section_states(batch_dir).items() if k != ("p001", "study_design")]
    assert all(s["state"] == "done" for s in others)
    plan = batch.plan(batch_dir)
    assert plan["extraction_calls"] == 0 and plan["terminal"][0]["name"] == "alpha.pdf / study_design"
    quiet = MockProvider()
    _execute(batch_dir, quiet, tmp_path)
    assert not quiet.calls()


@pytest.mark.parametrize("response", [status(404), status(405), status(400, code="model_not_found")])
def test_missing_endpoint_or_model_stops_and_asks_for_a_new_run(tmp_path, response):
    write_review(tmp_path / "r", workers=1)
    mock = MockProvider()
    mock.script["extract"] = [response]
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs",
                                      str(write_pdfs(tmp_path / "p")), "--yes", "--runs", str(tmp_path / "runs")],
                                     mock=mock)
    assert code == 1 and len(mock.calls()) == 1
    assert "start a new run" in console.text and "review resume" not in console.text


def test_rejected_key_stop_still_advises_resume(tmp_path):
    write_review(tmp_path / "r", workers=1)
    mock = MockProvider()
    mock.script["extract"] = [status(401, code="invalid_api_key")]
    code, _, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(write_pdfs(tmp_path / "p")),
                                   "--yes", "--runs", str(tmp_path / "runs")], mock=mock)
    assert code == 1 and "review resume" in console.text and "new run" not in console.text


def test_local_protocol_error_is_not_sent_and_terminal_for_the_section(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    mock = MockProvider()
    mock.script["extract"] = [httpx.LocalProtocolError("bad header")]
    _execute(batch_dir, mock, tmp_path)
    attempts = _attempts(batch_dir)
    assert [a["status"] for a in attempts] == ["not_sent"] and attempts[0]["local"] == "terminal"
    state = _state(batch_dir)
    assert state["terminal"] and "nothing was sent" in state["cause"]
    assert _state(batch_dir, section="follow_up")["state"] == "done"


def test_unusable_endpoint_scheme_stops_the_batch_for_a_new_run(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    mock = MockProvider()
    mock.script["extract"] = [httpx.UnsupportedProtocol("ftp")]
    result = _execute(batch_dir, mock, tmp_path)
    assert result["stop_remedy"] == "new_run" and len(mock.calls()) == 1
    assert _attempts(batch_dir)[0]["status"] == "not_sent"


def test_connection_and_proxy_refusals_are_retried_then_left_for_resume(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    mock = MockProvider()
    mock.script["extract"] = [httpx.ProxyError("proxy said no"), httpx.ConnectError("refused"),
                              httpx.ConnectTimeout("slow")]
    _execute(batch_dir, mock, tmp_path)
    assert [a["status"] for a in _attempts(batch_dir)] == ["not_sent"] * 3
    state = _state(batch_dir)
    assert state["state"] == "failed" and not state.get("terminal")
    assert "after 3 attempts; nothing was charged" in state["cause"]
    assert batch.plan(batch_dir)["extraction_calls"] == 1          # resume may try it again


@pytest.mark.parametrize("error", [httpx.WriteError("cut"), httpx.WriteTimeout("slow write"),
                                   httpx.RemoteProtocolError("closed"), RuntimeError("unexpected")])
def test_partial_writes_and_unknown_failures_stay_uncertain(tmp_path, error):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    mock = MockProvider()
    mock.script["extract"] = [error]
    _execute(batch_dir, mock, tmp_path)
    attempts = _attempts(batch_dir)
    assert [a["status"] for a in attempts] == ["uncertain"] and attempts[0]["cost"]["basis"] == "possibly charged"
    state = _state(batch_dir)
    assert state["state"] == "uncertain" and state["stage"] == "extracting answers"
    assert batch.plan(batch_dir)["extraction_calls"] == 0


def test_lost_jev_call_is_uncertain_at_the_selection_stage(tmp_path):
    _, batch_dir = _prepare(tmp_path, mode="jev", pdfs=("alpha",))
    mock = MockProvider()
    mock.script["jev"] = [httpx.ReadTimeout("lost")]
    _execute(batch_dir, mock, tmp_path)
    uncertain = [k for k, s in batch.section_states(batch_dir).items() if s["state"] == "uncertain"]
    assert len(uncertain) == 1
    assert _state(batch_dir, section=uncertain[0][1])["stage"] == "selecting passages"
    # A Jev attempt left "sending" by a killed process is also flagged at the selection stage.
    other = "follow_up" if uncertain[0][1] == "study_design" else "study_design"
    sdir = batch_dir / "papers" / "p001" / other
    (sdir / "state.json").unlink()
    (sdir / "scores.json").unlink()
    for saved in sdir.glob("jev.response-*.json"):
        saved.unlink()
    batch.write_json(sdir / "jev.attempts.json", [{"n": 1, "pass": 9, "purpose": "first", "status": "sending"}])
    assert batch.recover(batch_dir) == [("alpha.pdf", other)]
    assert _state(batch_dir, section=other)["stage"] == "selecting passages"


def test_a_readable_refusal_is_kept_and_never_repeated(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))

    def refuse(body):
        raw = responses_envelope(body, {})
        raw["output"][-1]["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]
        return httpx.Response(200, json=raw)
    mock = MockProvider()
    mock.script["extract"] = [refuse]
    _execute(batch_dir, mock, tmp_path)
    attempts = _attempts(batch_dir)
    assert [a["purpose"] for a in attempts] == ["first"] and attempts[0]["verdict"] == "refused"
    state = _state(batch_dir)
    assert state["cause"] == "the model refused" and state["terminal"]
    quiet = MockProvider()
    _execute(batch_dir, quiet, tmp_path)
    assert not quiet.calls()


def test_output_limit_after_the_low_effort_retry_is_terminal(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    incomplete = lambda body: httpx.Response(200, json=responses_envelope(body, {}, status="incomplete"))  # noqa: E731
    mock = MockProvider()
    mock.script["extract"] = [incomplete, incomplete]
    _execute(batch_dir, mock, tmp_path)
    assert [a["purpose"] for a in _attempts(batch_dir)] == ["first", "budget"]
    state = _state(batch_dir)
    assert state["terminal"] and "even at low reasoning effort" in state["cause"]


def test_every_kind_of_extra_attempt_stays_within_the_shown_cap(tmp_path):
    review, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    incomplete = lambda body: httpx.Response(200, json=responses_envelope(body, {}, status="incomplete"))  # noqa: E731
    garbled = lambda body: httpx.Response(200, json=responses_envelope(body, {}, text="not json"))  # noqa: E731
    mock = MockProvider()
    mock.script["extract"] = [incomplete, status(503), status(503), garbled, garbled, garbled]
    _execute(batch_dir, mock, tmp_path)
    attempts = _attempts(batch_dir)
    assert [a["purpose"] for a in attempts] == ["first", "budget", "retry", "retry", "repair"]
    assert len(attempts) == batch.attempt_caps(review)["extraction"]
    assert _state(batch_dir)["cause"] == "unreadable answer"


def test_backoff_waits_once_per_retry_and_a_stop_ends_a_real_wait(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    waits = []
    mock = MockProvider()
    mock.script["extract"] = [status(503), status(503), None]
    _execute(batch_dir, mock, tmp_path, sleep=waits.append)
    assert waits == [2.0, 4.0]                                    # one call per wait, no polling loop
    record = batch.load_batch(batch_dir)
    run = batch._Run(batch_dir, record, None, KEYS, resend_uncertain=False, sleep=batch.time.sleep, out=QUIET,
                     cache=None)
    threading.Timer(0.05, run.stop, args=("test stop",)).start()
    started = batch.time.monotonic()
    run.wait(30)
    assert batch.time.monotonic() - started < 5


def test_repeated_resumes_never_rebuy_answered_or_uncertain_calls(tmp_path):
    _, batch_dir = _prepare(tmp_path, mode="jev")
    mock = MockProvider()
    mock.script["extract"] = [httpx.ReadTimeout("lost")]
    _execute(batch_dir, mock, tmp_path)
    before = batch.section_states(batch_dir)
    assert sorted(s["state"] for s in before.values()) == ["done", "done", "done", "uncertain"]
    for _ in range(3):
        quiet = MockProvider()
        _execute(batch_dir, quiet, tmp_path)
        assert not quiet.calls()
    after = batch.section_states(batch_dir)
    assert {k: v["state"] for k, v in after.items()} == {k: v["state"] for k, v in before.items()}


# ------------------------------------------------------------------ credentials

@pytest.mark.parametrize("bad", ["sk-ünïcode-key", "sk-key with space", "sk-key\x07bell"])
def test_a_key_that_cannot_be_a_header_is_refused_without_showing_it(tmp_path, bad):
    with pytest.raises(provider.CredentialInvalid) as caught:
        provider.credential(KEY_ENV, environ={KEY_ENV: bad}, cwd=tmp_path)
    assert bad not in str(caught.value) and KEY_ENV in str(caught.value)
    write_review(tmp_path / "r")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs",
                                      str(write_pdfs(tmp_path / "p")), "--runs", str(tmp_path / "runs")],
                                     environ={KEY_ENV: bad})
    assert code == 2 and not mock.calls() and not console.asked
    assert bad not in console.text and bad.strip() not in console.text


def test_http_refuses_a_bad_header_before_the_network(tmp_path):
    mock = MockProvider()
    outcome = provider.Http(transport=mock.transport()).post("https://llm.example.test/v1", {"a": 1}, "kéy")
    assert outcome.kind == "not_sent" and outcome.local == "terminal" and not mock.calls()
    assert provider.stop_cause(outcome) == ("the key value cannot be sent in an HTTP header", "resume")


# ------------------------------------------------------------------ confirmation and bounds

def test_confirmation_shows_calls_caps_and_estimates_and_declining_sends_nothing(tmp_path):
    write_review(tmp_path / "r", mode="jev", prices=(1.0, 4.0))
    console = Console(answer="n")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs",
                                      str(write_pdfs(tmp_path / "pdfs")), "--runs", str(tmp_path / "runs")],
                                     console=console)
    assert code == 1 and not mock.calls() and "Nothing was sent." in console.text
    text = console.text
    assert "4 new call(s)" in text
    assert "extraction: 20 for 4 call(s) (5 per call" in text and "Jev (Vercel AI Gateway): 16 for 4 call(s)" in text
    assert "not a limit" in text and "upper bound" not in text
    assert "if every allowed attempt is used" in text


def test_image_data_is_not_counted_as_text_and_is_flagged_as_unpriced():
    body = {"input": [{"role": "user", "content": [
        {"type": "input_text", "text": "x" * 30},
        {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 1_000_000, "detail": "high"}]}]}
    chars, images = batch._request_size(body)
    assert images == 1 and chars < 500


def test_a_paper_too_long_for_jev_is_named_and_excluded_before_confirmation(tmp_path, monkeypatch):
    write_review(tmp_path / "r", mode="jev")
    real = batch._jev_body

    def jev_body(document, section):
        if "alpha" in document["blocks"][0]["text"]:
            raise route.JevRequestTooLarge("This paper is too long for one Jev request; use whole-paper mode for it")
        return real(document, section)
    monkeypatch.setattr(batch, "_jev_body", jev_body)
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs",
                                      str(write_pdfs(tmp_path / "pdfs")), "--yes", "--runs", str(tmp_path / "runs")])
    assert "Not sent, and not counted below: alpha.pdf / study_design: This paper is too long" in console.text
    assert "2 new call(s)" in console.text                     # beta's two sections only
    assert len(mock.calls("jev")) == 2 and len(mock.calls("extract")) == 2
    batch_dir = Path(next(l for l in console.lines if l.startswith("Saved batch: ")).split(": ", 1)[1])
    state = _state(batch_dir)
    assert state["state"] == "failed" and state["terminal"] and state["stage"] == "selecting passages"
    assert _state(batch_dir, paper="p002")["state"] == "done"


def test_no_passages_is_terminal_and_excluded(tmp_path, monkeypatch):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    real = route.explain_selection

    def empty(document, section, routing, scores=None):
        value = real(document, section, routing, scores)
        return {**value, "selected_ids": []} if section["key"] == "follow_up" else value
    monkeypatch.setattr(route, "explain_selection", empty)
    plan = batch.plan(batch_dir)
    assert plan["extraction_calls"] == 1 and plan["not_sendable"][0]["reason"] == "no passages were selected"
    mock = MockProvider()
    _execute(batch_dir, mock, tmp_path)
    assert len(mock.calls()) == 1
    assert _state(batch_dir, section="follow_up")["terminal"]


# ------------------------------------------------------------------ inputs

def test_unusable_inputs_are_skipped_with_plain_reasons_and_the_rest_continue(tmp_path, monkeypatch):
    folder = write_pdfs(tmp_path / "pdfs", ("alpha", "beta", "gamma"))
    os.symlink(tmp_path / "nowhere.pdf", folder / "dangling.pdf")
    locked = folder / "locked.pdf"
    locked.write_bytes(b"%PDF-1.4 locked")
    locked.chmod(0)
    real_read = batch._read_pdf

    def read(path):
        if path.name == "beta.pdf":
            raise PermissionError(13, "Permission denied", str(path))
        return real_read(path)
    monkeypatch.setattr(batch, "_read_pdf", read)

    def parse(path):
        if path.name == "gamma.pdf":
            raise FileNotFoundError(2, "No such file", str(path))
        return fake_parse(path)
    review = config.load_review(write_review(tmp_path / "r"))
    try:
        batch_dir = batch.prepare(review, pdf_dir=folder, root=tmp_path / "runs", parse=parse, out=QUIET)
    finally:
        locked.chmod(0o600)
    record = batch.load_batch(batch_dir)
    assert [p["name"] for p in record["papers"]] == ["alpha.pdf"]
    reasons = {s["name"]: s["reason"] for s in record["skipped"]}
    assert reasons["dangling.pdf"] == "broken link"
    assert reasons["beta.pdf"] == "could not be read (permission denied)"
    assert reasons["gamma.pdf"] == "could not be read (it disappeared or is a broken link)"
    if getattr(os, "geteuid", lambda: 1)() != 0:            # root can read anything
        assert reasons["locked.pdf"] == "could not be read (permission denied)"
    assert str(tmp_path) not in json.dumps(record["skipped"])


def test_a_folder_with_no_readable_pdf_is_a_plain_error(tmp_path):
    folder = tmp_path / "pdfs"
    folder.mkdir()
    os.symlink(tmp_path / "gone.pdf", folder / "gone.pdf")
    write_review(tmp_path / "r")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(folder),
                                      "--runs", str(tmp_path / "runs")])
    assert code == 2 and not mock.calls() and "Traceback" not in console.text
    assert "No readable PDF files" in console.text and "gone.pdf: broken link" in console.text
    code, _, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(tmp_path / "missing"),
                                   "--runs", str(tmp_path / "runs")])
    assert code == 2 and "is not a folder" in console.text


# ------------------------------------------------------------------ parse cache and parse record

def _real_like(sha, *, version="v1", fmt="fmt-v2", status="success", missing=()):
    document = make_document("cached")
    document.update(format=fmt, doc_id=sha, missing_pages=list(missing),
                    parser={"name": "docling", "version": version, "status": status})
    return document


def test_parse_cache_rejects_other_versions_formats_edits_and_other_files(tmp_path):
    sha = "a" * 64
    cache = batch.Cache(tmp_path, parser_id="v1", document_format="fmt-v2")
    assert cache.put_document(sha, _real_like(sha))
    assert cache.document(sha) is not None
    assert batch.Cache(tmp_path, parser_id="v2", document_format="fmt-v2").document(sha) is None
    path = next((tmp_path / "parsed").glob("*.json"))
    stored = json.loads(path.read_text())
    for change in ({"format": "fmt-v1"}, {"doc_id": "b" * 64}, {"parser": {"version": "v0", "status": "success"}}):
        edited = {**stored, "document": {**stored["document"], **change}}
        edited["document_sha256"] = batch.digest(edited["document"])
        path.write_text(json.dumps(edited))
        assert cache.document(sha) is None, change
    tampered = {**stored, "document": {**stored["document"], "blocks": []}}
    path.write_text(json.dumps(tampered))
    assert cache.document(sha) is None                            # content no longer matches its hash
    path.write_text("{not json")
    assert cache.document(sha) is None


def test_partial_parses_are_used_but_never_cached_and_their_record_is_kept(tmp_path):
    calls = []

    def partial(path):
        calls.append(path.name)
        document = fake_parse(path)
        document.update(missing_pages=[2], warnings=[f"Could not read page 2 of {path}\x1b[31m", 7],
                        parser={"name": "fake", "status": "partial_success"})
        return document
    review = config.load_review(write_review(tmp_path / "r"))
    folder = write_pdfs(tmp_path / "pdfs", ("alpha",))
    for _ in range(2):
        batch_dir = batch.prepare(review, pdf_dir=folder, root=tmp_path / "runs", parse=partial, out=QUIET)
    assert calls == ["alpha.pdf", "alpha.pdf"]                    # parsed again: never reused
    paper = batch.load_batch(batch_dir)["papers"][0]
    assert paper["parser_status"] == "partial_success" and paper["missing_pages"] == [2]
    assert paper["parse_warnings"] == ["Could not read page 2 of the PDF [31m"]
    assert str(folder) not in json.dumps(paper)


def test_complete_parses_are_reused_by_content(tmp_path):
    calls = []

    def parse(path):
        calls.append(path.name)
        return fake_parse(path)
    review = config.load_review(write_review(tmp_path / "r"))
    folder = write_pdfs(tmp_path / "pdfs", ("alpha",))
    batch.prepare(review, pdf_dir=folder, root=tmp_path / "runs", parse=parse, out=QUIET)
    batch_dir = batch.prepare(review, pdf_dir=folder, root=tmp_path / "runs", parse=parse, out=QUIET)
    assert calls == ["alpha.pdf"]
    assert batch.load_batch(batch_dir)["papers"][0]["parser_status"] == "unknown"


def test_selection_records_which_figure_pixels_were_sent():
    blocks = [{"id": "b1", "index": 0, "anchor": "fig-1", "kind": "picture", "figure": {"data_url": "data:1"}},
              {"id": "b2", "index": 1, "anchor": "fig-2", "kind": "picture", "figure": {"data_url": "data:2"}},
              {"id": "b3", "index": 2, "anchor": "fig-3", "kind": "picture", "figure": None},
              {"id": "b4", "index": 3, "anchor": "text-1", "kind": "text"}]
    body = {"input": [{"role": "system", "content": "rules"},
                      {"role": "user", "content": [{"type": "input_text", "text": "x"},
                                                   {"type": "input_image", "image_url": "data:1"}]}]}
    assert batch.figure_record(blocks, body) == {"images_sent": 1, "figures_sent": ["fig-1"],
                                                 "figures_not_sent": ["fig-2", "fig-3"], "figures_not_sent_count": 2}


def test_selection_json_carries_the_figure_record(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))
    _execute(batch_dir, MockProvider(), tmp_path)
    selection = json.loads((batch_dir / "papers" / "p001" / "study_design" / "selection.json").read_text())
    assert selection["images_sent"] == 0 and selection["figures_not_sent"] == []


# ------------------------------------------------------------------ lone surrogates

def test_a_lone_surrogate_in_an_answer_is_saved_losslessly_and_delivered(tmp_path):
    _, batch_dir = _prepare(tmp_path, pdfs=("alpha",))

    def answer(body):
        fields = default_fields(body)
        if "setting" in fields:
            fields["setting"]["value"] = "Northland \ud800 schools"
        raw = responses_envelope(body, fields)
        raw["output"][-1]["content"][0]["text"] = json.dumps({"fields": fields}, ensure_ascii=True)
        return httpx.Response(200, content=json.dumps(raw, ensure_ascii=True).encode(),
                              headers={"content-type": "application/json"})
    mock = MockProvider()
    mock.script["extract"] = [answer]
    _execute(batch_dir, mock, tmp_path)
    assert _state(batch_dir)["state"] == "done"
    saved = json.loads((batch_dir / "papers" / "p001" / "study_design" / "answer.json").read_text())
    assert saved["fields"]["setting"]["value"] == "Northland \ud800 schools"
    assert batch.digest({"v": "\ud800"}) != batch.digest({"v": "\ud801"})
    path = delivery.write_workbook(batch_dir)
    assert load_workbook(path)["Results"].cell(3, 2).value is not None


# ------------------------------------------------------------------ platforms

def test_show_prompt_works_where_fcntl_does_not_exist(tmp_path):
    review_dir = write_review(tmp_path / "r")
    src = Path(batch.__file__).resolve().parents[1]
    code = ("import sys; sys.modules['fcntl'] = None\n"
            "from review_pipeline import cli\n"
            f"sys.exit(cli.main(['show-prompt', '--review', {str(review_dir)!r}, 'follow_up'], environ={{}}))\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(src)})
    assert done.returncode == 0, done.stderr
    assert "Follow-up" in done.stdout


def test_windows_style_lock_excludes_a_second_runner(tmp_path, monkeypatch):
    held = set()

    class FakeMsvcrt:
        LK_NBLCK, LK_UNLCK = 2, 0

        @staticmethod
        def locking(fd, mode, size):
            key = os.fstat(fd).st_ino
            if mode == FakeMsvcrt.LK_NBLCK:
                if key in held:
                    raise OSError(36, "Resource deadlock avoided")
                held.add(key)
            else:
                held.discard(key)
    monkeypatch.setattr(batch, "fcntl", None)
    monkeypatch.setattr(batch, "msvcrt", FakeMsvcrt)
    with batch.batch_lock(tmp_path):
        with pytest.raises(batch.BatchError, match="another process"):
            with batch.batch_lock(tmp_path):
                pass
    with batch.batch_lock(tmp_path):
        pass
    monkeypatch.setattr(batch, "msvcrt", None)
    with pytest.raises(batch.BatchError, match="macOS, Linux and Windows"):
        with batch.batch_lock(tmp_path):
            pass


def test_resume_names_terminal_failures_sends_nothing_and_reports_unfinished(tmp_path):
    write_review(tmp_path / "r", workers=1)
    mock = MockProvider()
    mock.script["extract"] = [status(413)]
    pdfs = str(write_pdfs(tmp_path / "p", ("alpha",)))
    code, _, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", pdfs, "--yes",
                                   "--runs", str(tmp_path / "runs")], mock=mock)
    assert code == 1
    batch_dir = next(l for l in console.lines if l.startswith("Saved batch: ")).split(": ", 1)[1]
    for _ in range(2):
        code, quiet, console = review_cmd(["resume", batch_dir, "--runs", str(tmp_path / "runs")])
        assert code == 1 and not quiet.calls() and not console.asked
        assert "Not sent again (failed under these settings; needs a new run): alpha.pdf / study_design" in console.text
