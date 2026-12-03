"""Offline checks of preparing, running, recovering and delivering a batch. Mock HTTP only."""
import json
import shutil


import httpx
import pytest
from openpyxl import load_workbook

from review_pipeline import batch, config, delivery, prompts, provider, route
from batch_fixtures import (DUMMY_JEV_KEY, DUMMY_KEY, ENDPOINT, MODEL, MockProvider, all_text, default_fields,
                            fake_parse, responses_envelope, write_pdfs, write_review)

KEYS = {"extraction": DUMMY_KEY, "jev": DUMMY_JEV_KEY}


def _run(tmp_path, *, mode="whole", mock=None, pdfs=("alpha", "beta"), review_kwargs=None, runs=None, **execute):
    review_dir = write_review(tmp_path / f"review-{mode}", mode=mode, **(review_kwargs or {}))
    review = config.load_review(review_dir)
    folder = write_pdfs(tmp_path / "pdfs", pdfs)
    runs = runs or tmp_path / "runs"
    batch_dir = batch.prepare(review, pdf_dir=folder, root=runs, review_dir=review_dir, parse=fake_parse, out=lambda *_: None)
    mock = mock or MockProvider()
    http = provider.Http(transport=mock.transport())
    result = batch.execute(batch_dir, http=http, keys=KEYS, cache_dir=runs / "cache", sleep=lambda s: None,
                           out=lambda *_: None, **execute)
    return review, batch_dir, mock, result


def _answer(batch_dir, paper="p001", section="study_design"):
    return json.loads((batch_dir / "papers" / paper / section / "answer.json").read_text())


def _state(batch_dir, paper="p001", section="study_design"):
    return json.loads((batch_dir / "papers" / paper / section / "state.json").read_text())


def _attempts(batch_dir, paper="p001", section="study_design", prefix=""):
    path = batch_dir / "papers" / paper / section / f"{prefix}attempts.json"
    return json.loads(path.read_text()) if path.exists() else []


# ------------------------------------------------------------------ whole mode

def test_whole_mode_sends_the_configured_request_and_no_jev(tmp_path):
    review, batch_dir, mock, result = _run(tmp_path, mode="whole")
    assert result["stop_cause"] is None
    assert not mock.calls("jev")
    calls = mock.calls("extract")
    assert len(calls) == 4                                  # two papers x two sections
    sent = calls[0]
    assert sent["url"] == ENDPOINT
    assert sent["authorization"] == "Bearer " + DUMMY_KEY
    body = sent["body"]
    section = next(s for s in review["sections"] if s["key"] in body["text"]["format"]["name"])
    assert body["model"] == MODEL and body["max_output_tokens"] == 4000
    assert body["reasoning"] == {"effort": "medium"}
    assert body["input"][0] == {"role": "system", "content": prompts.instructions(review, section)}
    assert body["text"]["format"]["strict"] is True
    assert body["text"]["format"]["schema"] == prompts.response_schema(section)
    document = json.loads((batch_dir / "papers" / "p001" / "document.json").read_text())
    user_text = "".join(p["text"] for p in body["input"][1]["content"])
    assert all(b["anchor"] in user_text for b in document["blocks"])       # the whole paper
    selection = json.loads((batch_dir / "papers" / "p001" / "study_design" / "selection.json").read_text())
    assert selection["share"] == 1.0
    assert _answer(batch_dir)["state"] == "complete"
    assert _state(batch_dir)["state"] == "done"


def test_plan_names_services_and_estimates_without_calls(tmp_path):
    review_dir = write_review(tmp_path / "r", mode="jev", prices=(1.0, 4.0))
    review = config.load_review(review_dir)
    batch_dir = batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs"), root=tmp_path / "runs",
                              parse=fake_parse, out=lambda *_: None)
    plan = batch.plan(batch_dir)
    assert plan["extraction_calls"] == 4 and plan["jev_calls"] == 4
    hosts = {s["host"] for s in plan["services"]}
    assert hosts == {"llm.example.test", "ai-gateway.vercel.sh"}
    estimate = plan["estimate"]
    assert estimate["extraction_usd_estimate"] > 0
    assert estimate["output_tokens_cap"] == 4 * 4000
    caps = batch.attempt_caps(review)
    assert caps["extraction"] == 5 and caps["jev"] == 4             # first + 2 retries + budget + repair
    assert estimate["output_tokens_cap_all_attempts"] == 4 * 5 * 4000
    assert estimate["extraction_usd_estimate_all_attempts"] > estimate["extraction_usd_estimate"]
    assert {s["max_attempts"] for s in plan["services"]} == {20, 16}
    unpriced = batch.plan(batch.prepare(config.load_review(write_review(tmp_path / "u")), pdf_dir=tmp_path / "pdfs",
                                        root=tmp_path / "runs", parse=fake_parse, out=lambda *_: None))
    assert unpriced["estimate"]["extraction_usd_estimate"] is None and unpriced["estimate"]["basis"] == "unpriced"


def test_skipped_inputs_are_listed_and_one_bad_pdf_does_not_stop_the_rest(tmp_path):
    folder = write_pdfs(tmp_path / "pdfs", ("alpha",))
    (folder / "notes.txt").write_text("not a paper")
    (folder / "empty.pdf").write_bytes(b"")
    (folder / "copy.pdf").write_bytes((folder / "alpha.pdf").read_bytes())
    (folder / "broken.pdf").write_bytes(b"%PDF BROKEN")
    review = config.load_review(write_review(tmp_path / "r"))
    batch_dir = batch.prepare(review, pdf_dir=folder, root=tmp_path / "runs", parse=fake_parse, out=lambda *_: None)
    record = batch.load_batch(batch_dir)
    assert [p["name"] for p in record["papers"]] == ["alpha.pdf"]
    reasons = {s["name"]: s["reason"] for s in record["skipped"]}
    assert reasons["notes.txt"] == "not a PDF" and reasons["empty.pdf"] == "empty file"
    assert "same file content as alpha.pdf" in reasons["copy.pdf"]
    assert "could not be parsed" in reasons["broken.pdf"]


def test_new_runs_reprocess_the_folder_without_global_duplicate_skipping(tmp_path):
    _, first, _, _ = _run(tmp_path)
    review = config.load_review(tmp_path / "review-whole")
    second = batch.prepare(review, pdf_dir=tmp_path / "pdfs", root=tmp_path / "runs", parse=fake_parse,
                           out=lambda *_: None)
    assert second != first
    assert len(batch.load_batch(second)["papers"]) == 2
    assert batch.plan(second)["extraction_calls"] == 4


def test_workers_run_sections_concurrently(tmp_path):
    mock = MockProvider(delay=0.05)
    _run(tmp_path, mock=mock, review_kwargs={"workers": 4})
    assert mock.peak > 1
    single = MockProvider(delay=0.01)
    _run(tmp_path / "one", mock=single, review_kwargs={"workers": 1})
    assert single.peak == 1


# ------------------------------------------------------------------ Jev routing and cache

def test_jev_sees_descriptions_and_extraction_sees_rules(tmp_path):
    review, batch_dir, mock, _ = _run(tmp_path, mode="jev")
    jev = mock.calls("jev")
    assert len(jev) == 4 and all(c["authorization"] == "Bearer " + DUMMY_JEV_KEY for c in jev)
    definitions = [c["body"]["state"]["category_definition"] for c in jev]
    design = next(d for d in definitions if "study_design" in d)
    assert "Pupil counts at enrollment" in design and "Passages describing the schools" in design
    assert "Record the number enrolled" not in design
    extract = next(c["body"] for c in mock.calls("extract") if "study_design" in c["body"]["text"]["format"]["name"])
    assert "Record the number enrolled before withdrawals." in extract["input"][0]["content"]
    selection = json.loads((batch_dir / "papers" / "p001" / "study_design" / "selection.json").read_text())
    assert 0 < selection["share"] < 1
    # the review's first_page list pins page 1 for study_design only
    assert any("first_page" in r for r in selection["reasons"].values())
    other = json.loads((batch_dir / "papers" / "p001" / "follow_up" / "selection.json").read_text())
    assert not any("first_page" in r for r in other["reasons"].values())


def test_jev_cache_reuse_follows_content_not_location_or_rules(tmp_path):
    runs = tmp_path / "runs"
    _, _, first, _ = _run(tmp_path, mode="jev", runs=runs)
    assert len(first.calls("jev")) == 4

    def again(folder, **review_kwargs):
        review_dir = write_review(tmp_path / "edit", mode="jev", **review_kwargs)
        mock = MockProvider()
        batch_dir = batch.prepare(config.load_review(review_dir), pdf_dir=folder, root=runs, parse=fake_parse,
                                  out=lambda *_: None)
        batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS, cache_dir=runs / "cache",
                      sleep=lambda s: None, out=lambda *_: None)
        return mock, batch_dir

    moved = tmp_path / "moved"
    shutil.copytree(tmp_path / "pdfs", moved)
    mock, _ = again(moved)
    assert not mock.calls("jev")                                       # same content elsewhere: reused
    from batch_fixtures import STUDY_DESIGN
    mock, _ = again(moved, study_design=STUDY_DESIGN.replace("Record the number enrolled before withdrawals.",
                                                             "Record the number analysed."))
    assert not mock.calls("jev")                                       # a rule edit: reused
    mock, batch_dir = again(moved, threshold=0.95)
    assert not mock.calls("jev")                                       # a threshold edit: reselect only
    mock, _ = again(moved, study_design=STUDY_DESIGN.replace("Where the study took place.",
                                                             "Country, region and school type."))
    assert len(mock.calls("jev")) == 2                                 # an about edit: that section only
    assert all("study_design" in c["body"]["state"]["category_definition"] for c in mock.calls("jev"))


def test_unreadable_jev_scores_get_one_repeat_then_fail_the_section(tmp_path):
    mock = MockProvider()
    bad = lambda body: httpx.Response(200, json={"model": route.JEV_MODEL, "answers": {}})
    mock.script["jev"] = [bad, bad]
    _, batch_dir, mock, _ = _run(tmp_path, mode="jev", mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    states = {s: _state(batch_dir, section=s) for s in ("study_design", "follow_up")}
    failed = [s for s, v in states.items() if v["state"] == "failed"]
    assert len(failed) == 1 and states[failed[0]]["stage"] == "selecting passages"
    assert [a["purpose"] for a in _attempts(batch_dir, section=failed[0], prefix="jev.")] == ["first", "repair"]


# ------------------------------------------------------------------ answers

def test_malformed_sibling_and_bad_citation_are_flagged_per_field(tmp_path):
    mock = MockProvider()

    def fields(body):
        value = default_fields(body)
        if "enrollment" in value:
            value["enrollment"]["value"] = "one hundred and twenty"          # wrong type
            value["setting"]["anchors"] = ["source-not-sent"]
        return value
    mock.fields = fields
    _, batch_dir, _, _ = _run(tmp_path, mock=mock, pdfs=("alpha",))
    answer = _answer(batch_dir)
    assert answer["state"] == "partial"
    assert answer["fields"]["setting"]["readable"] and "bad_citation" in answer["fields"]["setting"]["flags"]
    assert answer["fields"]["setting"]["value"] == "Northland, rural primary schools"
    assert not answer["fields"]["enrollment"]["readable"]
    assert _state(batch_dir)["state"] == "done"                        # usable answers are kept, no repeat
    assert len(_attempts(batch_dir)) == 1


def test_workbook_distinguishes_zero_no_markers_blank_and_failure(tmp_path):
    mock = MockProvider()
    papers = iter(range(100))

    def fields(body):
        value = default_fields(body)
        if "enrollment" in value:
            value["enrollment"].update(value=0)
            value["setting"].update(value=None, status="not_reported", basis="not_found_in_supplied_evidence", anchors=[])
        else:
            value["retention_assessed"].update(value=False)
        return value
    mock.fields = fields
    # beta's follow_up fails outright; alpha's follow_up answers No
    def reject(body):
        return httpx.Response(400, json={"error": {"message": "secret detail", "code": "invalid_request"}})
    review_dir = write_review(tmp_path / "r", workers=1)
    review = config.load_review(review_dir)
    batch_dir = batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs"), root=tmp_path / "runs",
                              parse=fake_parse, out=lambda *_: None)
    mock.script["extract"] = [None, None, None, reject]
    batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS, cache_dir=tmp_path / "c",
                  sleep=lambda s: None, out=lambda *_: None)
    path = delivery.write_workbook(batch_dir)
    book = load_workbook(path)
    sheet = book["Results"]
    headings = [c.value for c in sheet[2]]
    assert headings == ["Paper", "Setting", "Enrollment", "Retention assessed?"]
    alpha, beta = [[c for c in row] for row in sheet.iter_rows(min_row=3)]
    assert alpha[0].value == "alpha.pdf"
    assert alpha[1].value == "N/R"
    assert alpha[2].value == 0 and alpha[2].data_type == "n"
    assert alpha[3].value == "No"
    assert beta[3].value is None and "No answer" in beta[3].comment.text
    status = {(r[0], r[1]): r for r in book["Run status"].iter_rows(min_row=2, values_only=True)}
    assert status[("beta.pdf", "Follow-up")][2] == "failed"
    assert "HTTP 400" in status[("beta.pdf", "Follow-up")][4]
    assert "secret detail" not in all_text(batch_dir)
    evidence = list(book["Evidence"].iter_rows(min_row=2, values_only=True))
    assert any(r[2] == "Enrollment" and r[6] for r in evidence)        # anchors kept


def test_answer_reader_unit_cases():
    section = {"fields": [{"key": "n", "type": "number"}, {"key": "flag", "type": "yes_no"},
                          {"key": "text", "type": "text", "max_words": 2}]}
    body = {"model": "m", "text": None}
    fields = {"n": {"value": 0, "status": "reported", "basis": "reported", "anchors": ["a"], "note": ""},
              "flag": {"value": None, "status": "not_applicable", "basis": "not_applicable", "anchors": [], "note": ""},
              "text": {"value": "three long words", "status": "reported", "basis": "reported", "anchors": ["#a"], "note": ""}}
    from review_pipeline import answers
    result = answers.read_answer(responses_envelope(body, fields), section, {"a"})
    assert result["state"] == "complete"
    assert answers.cell_value(result["fields"]["n"]) == 0
    assert answers.cell_value(result["fields"]["flag"]) == "N/A"
    assert "over_word_limit" in result["fields"]["text"]["flags"]
    assert "bad_citation" not in result["fields"]["text"]["flags"]
    assert answers.read_answer(responses_envelope(body, {}, text="{not json"), section, set())["state"] == "unreadable"
    assert answers.read_answer(responses_envelope(body, {}, status="incomplete"), section, set())["state"] == "budget"


# ------------------------------------------------------------------ retries, repair, budget, stops

def test_safe_failures_are_retried_a_limited_number_of_times(tmp_path):
    mock = MockProvider()
    unavailable = lambda body: httpx.Response(503, json={"error": {"code": "overloaded"}})
    mock.script["extract"] = [httpx.ConnectError("refused"), unavailable, None,
                              unavailable, unavailable, unavailable]
    _, batch_dir, mock, _ = _run(tmp_path, mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    first = _attempts(batch_dir, section="study_design")
    assert [a["status"] for a in first] == ["not_sent", "http_error", "received"]
    assert [a["purpose"] for a in first] == ["first", "retry", "retry"]
    second = _attempts(batch_dir, section="follow_up")
    assert len(second) == 1 + batch.MAX_TRANSPORT_RETRIES
    assert _state(batch_dir, section="follow_up")["cause"] == "service unavailable (HTTP 503) after 3 attempts"
    assert not _state(batch_dir, section="follow_up").get("terminal")     # resume may try again


def test_long_retry_after_is_not_waited_for(tmp_path):
    mock = MockProvider()
    limited = lambda body: httpx.Response(429, headers={"retry-after": "3600"}, json={})
    mock.script["extract"] = [limited]
    _, batch_dir, _, _ = _run(tmp_path, mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    assert len(_attempts(batch_dir)) == 1
    assert _state(batch_dir)["cause"].startswith("rate limited (HTTP 429); the provider asked to wait 3600 s")


def test_output_limit_gets_one_low_effort_retry(tmp_path):
    mock = MockProvider()
    mock.script["extract"] = [lambda body: httpx.Response(200, json=responses_envelope(body, {}, status="incomplete"))]
    _, batch_dir, mock, _ = _run(tmp_path, mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    attempts = _attempts(batch_dir)
    assert [a["purpose"] for a in attempts] == ["first", "budget"]
    assert mock.calls("extract")[1]["body"]["reasoning"] == {"effort": "low"}
    assert _state(batch_dir)["state"] == "done"


def test_unreadable_answer_gets_one_repair_then_fails(tmp_path):
    mock = MockProvider()
    garbled = lambda body: httpx.Response(200, json=responses_envelope(body, {}, text="not json at all"))
    mock.script["extract"] = [garbled, garbled]
    _, batch_dir, _, _ = _run(tmp_path, mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    assert [a["purpose"] for a in _attempts(batch_dir)] == ["first", "repair"]
    state = _state(batch_dir)
    assert state["state"] == "failed" and state["cause"] == "unreadable answer"
    assert _state(batch_dir, section="follow_up")["state"] == "done"


def test_rejected_credentials_stop_the_batch_and_resume_continues(tmp_path):
    mock = MockProvider()
    mock.script["extract"] = [lambda body: httpx.Response(401, json={"error": {"code": "invalid_api_key"}})]
    _, batch_dir, mock, result = _run(tmp_path, mock=mock, review_kwargs={"workers": 1})
    assert result["stop_cause"] == "extraction credentials rejected (HTTP 401)"
    assert result["stop_remedy"] == "resume"
    assert len(mock.calls("extract")) == 1                              # nothing after the stop
    assert all(s["state"] == "pending" for s in batch.section_states(batch_dir).values())
    again = MockProvider()
    batch.execute(batch_dir, http=provider.Http(transport=again.transport()), keys=KEYS, cache_dir=tmp_path / "c",
                  sleep=lambda s: None, out=lambda *_: None)
    assert len(again.calls("extract")) == 4
    assert all(s["state"] == "done" for s in batch.section_states(batch_dir).values())


def test_lost_answer_is_uncertain_and_only_resent_on_request(tmp_path):
    mock = MockProvider()
    mock.script["extract"] = [httpx.ReadTimeout("lost")]
    _, batch_dir, mock, _ = _run(tmp_path, mock=mock, pdfs=("alpha",), review_kwargs={"workers": 1})
    assert len(mock.calls("extract")) == 2                              # the other section still ran
    state = _state(batch_dir)
    assert state["state"] == "uncertain" and "may have been charged" in state["cause"]
    assert _attempts(batch_dir)[0]["cost"]["basis"] == "possibly charged"
    plan = batch.plan(batch_dir)
    assert plan["extraction_calls"] == 0 and plan["uncertain"] == ["alpha.pdf / study_design"]
    quiet = MockProvider()
    batch.execute(batch_dir, http=provider.Http(transport=quiet.transport()), keys=KEYS, cache_dir=tmp_path / "c",
                  sleep=lambda s: None, out=lambda *_: None)
    assert not quiet.calls()
    assert batch.plan(batch_dir, resend_uncertain=True)["extraction_calls"] == 1
    batch.execute(batch_dir, http=provider.Http(transport=quiet.transport()), keys=KEYS, cache_dir=tmp_path / "c",
                  resend_uncertain=True, sleep=lambda s: None, out=lambda *_: None)
    assert len(quiet.calls()) == 1 and _state(batch_dir)["state"] == "done"


def test_recovery_uses_a_saved_response_and_flags_a_lost_one(tmp_path):
    review = config.load_review(write_review(tmp_path / "r", workers=1))
    batch_dir = batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs", ("alpha",)), root=tmp_path / "runs",
                              parse=fake_parse, out=lambda *_: None)
    document = json.loads((batch_dir / "papers" / "p001" / "document.json").read_text())
    section = review["sections"][0]
    body = batch.extraction_request(review, section, document["blocks"])
    saved = batch_dir / "papers" / "p001" / "study_design"
    # The process stopped after saving the response but before recording it.
    batch.write_json(saved / "attempts.json", [{"n": 1, "pass": 1, "purpose": "first", "status": "sending"}])
    batch.write_json(saved / "response-1.json", responses_envelope(body, default_fields(body), cost="0.002"))
    lost = batch_dir / "papers" / "p001" / "follow_up"
    batch.write_json(lost / "attempts.json", [{"n": 1, "pass": 1, "purpose": "first", "status": "sending"}])
    flagged = batch.recover(batch_dir)
    assert flagged == [("alpha.pdf", "follow_up")]
    mock = MockProvider()
    batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS, cache_dir=tmp_path / "c",
                  sleep=lambda s: None, out=lambda *_: None)
    assert not mock.calls()                                             # nothing bought twice
    assert _state(batch_dir)["state"] == "done"
    assert _state(batch_dir, section="follow_up")["state"] == "uncertain"


def test_one_process_at_a_time_and_frozen_record_is_checked(tmp_path):
    _, batch_dir, _, _ = _run(tmp_path, pdfs=("alpha",))
    with batch.batch_lock(batch_dir):
        with pytest.raises(batch.BatchError, match="another process"):
            batch.execute(batch_dir, http=None, keys=KEYS)
    record = json.loads((batch_dir / "batch.json").read_text())
    record["review"]["provider"]["model"] = "something-else"
    (batch_dir / "batch.json").write_text(json.dumps(record))
    with pytest.raises(batch.BatchError, match="changed after the batch was created"):
        batch.load_batch(batch_dir)


# ------------------------------------------------------------------ delivery and portability

def test_moved_batch_exports_identical_cells_and_reports_offline(tmp_path):
    mock = MockProvider()
    mock.script["extract"] = [lambda body: httpx.Response(200, json=responses_envelope(
        body, default_fields(body), cost="0.0031"))]
    _, batch_dir, _, _ = _run(tmp_path, mode="jev", mock=mock, review_kwargs={"prices": (1.0, 4.0), "workers": 1})
    original = delivery.write_workbook(batch_dir)
    before = {name: [[c.value for c in row] for row in load_workbook(original)[name].iter_rows()]
              for name in ("Results", "Evidence", "Run status")}
    moved = tmp_path / "elsewhere" / "batch"
    shutil.move(str(batch_dir), moved)
    for gone in ("pdfs", "review-jev", "runs"):
        shutil.rmtree(tmp_path / gone)
    rebuilt = delivery.write_workbook(moved, tmp_path / "rebuilt.xlsx")
    after = {name: [[c.value for c in row] for row in load_workbook(rebuilt)[name].iter_rows()]
             for name in ("Results", "Evidence", "Run status")}
    assert after == before
    value = delivery.report(moved)
    assert value["sections"] == {"answered": 4}
    assert value["calls"] == {"extraction": 4, "jev": 4, "jev_reused": 0}
    assert value["cost"]["complete"] and value["cost"]["unpriced_calls"] == 0
    assert set(value["cost"]["bases"]) == {"provider_reported", "configured_prices"}
    expected = 0.0031 + 3 * (1000 * 1.0 + 200 * 4.0) / 1e6 + 4 * 0.00012
    assert value["cost"]["known_usd"] == pytest.approx(expected)
    assert value["elapsed_s"] > 0
    assert 0 < value["share_sent"]["study_design"]["mean"] < 1
    text = delivery.format_report(value)
    assert "Share of each paper's text sent" in text and "$" in text


def test_unpriced_work_is_labelled(tmp_path):
    _, batch_dir, _, _ = _run(tmp_path, pdfs=("alpha",))
    value = delivery.report(batch_dir)
    assert value["cost"]["priced_calls"] == 0 and value["cost"]["unpriced_calls"] == 2
    assert "Cost: unpriced" in delivery.format_report(value)


def test_no_key_value_is_ever_saved(tmp_path):
    _, batch_dir, _, _ = _run(tmp_path, mode="jev")
    saved = all_text(batch_dir) + all_text(tmp_path / "runs")
    assert DUMMY_KEY not in saved and DUMMY_JEV_KEY not in saved
    record = batch.load_batch(batch_dir)
    assert record["review"]["provider"]["key_env"] == "EXAMPLE_LLM_KEY"


def test_review_changes_name_each_edit():
    from batch_fixtures import STUDY_DESIGN  # noqa: F401
    frozen = {"topic": "t", "shared_rules": "", "workers": 2, "provider": {"model": "a"}, "routing": {"threshold": .4},
              "sections": [{"key": "s", "title": "S", "fields": [{"key": "f", "rule": "old"}]}]}
    current = json.loads(json.dumps(frozen))
    current["provider"]["model"] = "b"
    current["sections"][0]["fields"][0]["rule"] = "new"
    current["sections"].append({"key": "t", "fields": []})
    assert batch.review_changes(frozen, current) == ["provider.model changed", "section s: f.rule changed",
                                                     "section t added"]


def test_credentials_come_from_environment_then_dotenv(tmp_path):
    with pytest.raises(provider.CredentialMissing, match="EXAMPLE_LLM_KEY"):
        provider.credential("EXAMPLE_LLM_KEY", review_dir=tmp_path, environ={}, cwd=tmp_path)
    (tmp_path / ".env").write_text("EXAMPLE_LLM_KEY=from-dotenv\n")
    assert provider.credential("EXAMPLE_LLM_KEY", review_dir=tmp_path, environ={}, cwd=tmp_path) == "from-dotenv"
    assert provider.credential("EXAMPLE_LLM_KEY", review_dir=tmp_path, environ={"EXAMPLE_LLM_KEY": "env"}) == "env"


def test_a_recovered_response_is_priced(tmp_path):
    review = config.load_review(write_review(tmp_path / "r", workers=1, prices=(1.0, 4.0)))
    batch_dir = batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs", ("alpha",)), root=tmp_path / "runs",
                              parse=fake_parse, out=lambda *_: None)
    document = json.loads((batch_dir / "papers" / "p001" / "document.json").read_text())
    body = batch.extraction_request(review, review["sections"][0], document["blocks"])
    saved = batch_dir / "papers" / "p001" / "study_design"
    batch.write_json(saved / "attempts.json", [{"n": 1, "pass": 1, "purpose": "first", "status": "sending"}])
    batch.write_json(saved / "response-1.json", responses_envelope(body, default_fields(body)))
    batch.recover(batch_dir)
    cost = _attempts(batch_dir)[0]["cost"]
    assert cost["basis"] == "configured_prices" and cost["usd"] == pytest.approx((1000 + 200 * 4) / 1e6)
