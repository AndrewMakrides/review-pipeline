"""Offline checks of the ``review`` command: the five commands, confirmation, keys and errors."""
import json
import shutil

import httpx
from openpyxl import load_workbook

from review_pipeline import cli, config, prompts
from batch_fixtures import (DUMMY_JEV_KEY, DUMMY_KEY, ENDPOINT, KEY_ENV, LATEST_FOLLOW_UP, MockProvider, all_text,
                            fake_parse, write_pdfs, write_review)

ENV = {KEY_ENV: DUMMY_KEY, "AI_GATEWAY_API_KEY": DUMMY_JEV_KEY}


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

    def path_after(self, label):
        return next(line.split(": ", 1)[1] for line in self.lines if line.startswith(label + ": "))


def review_cmd(argv, *, mock=None, console=None, environ=ENV):
    mock = mock or MockProvider()
    console = console or Console()
    code = cli.main(argv, transport=mock.transport(), environ=dict(environ), ask=console.ask, out=console.out,
                    sleep=lambda s: None, parse=fake_parse)
    return code, mock, console


def test_show_prompt_prints_the_outgoing_instructions_without_credentials(tmp_path, monkeypatch):
    review_dir = write_review(tmp_path / "my_review")
    monkeypatch.chdir(tmp_path)
    code, mock, console = review_cmd(["show-prompt", "--review", "my_review", "follow_up"], environ={})
    assert code == 0 and not mock.calls()
    review = config.load_review(review_dir)
    shown = console.lines[0]
    assert shown == prompts.instructions(review, review["sections"][1])
    order = [shown.index(t) for t in ("Report what the paper states.", "# Section: Follow-up",
                                      "Yes when any outcome was measured", "Answer format (fixed by the engine)")]
    assert order == sorted(order)
    code, mock, console = review_cmd(["run", "--review", "my_review", "--pdfs", str(write_pdfs(tmp_path / "pdfs")),
                                      "--yes", "--runs", str(tmp_path / "runs")])
    sent = next(c["body"] for c in mock.calls() if c["body"]["text"]["format"]["name"] == "answers_follow_up")
    assert sent["input"][0]["content"] == shown                          # character for character


def test_show_prompt_unknown_section_names_the_sections(tmp_path):
    write_review(tmp_path / "r")
    code, _, console = review_cmd(["show-prompt", "--review", str(tmp_path / "r"), "folow_up"], environ={})
    assert code == 2 and "follow_up" in console.text and "study_design" in console.text


def test_declining_sends_nothing_and_says_where_text_would_go(tmp_path):
    write_review(tmp_path / "r", mode="jev")
    console = Console(answer="n")
    folder = write_pdfs(tmp_path / "pdfs")
    (folder / "notes.docx").write_text("x")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(folder),
                                      "--runs", str(tmp_path / "runs")], console=console)
    assert code == 1 and not mock.calls()
    assert console.asked and "Nothing was sent." in console.text
    assert "llm.example.test" in console.text and "ai-gateway.vercel.sh" in console.text
    assert "Skipped notes.docx: not a PDF" in console.text
    assert "unpriced" in console.text


def test_missing_key_stops_before_confirmation(tmp_path):
    write_review(tmp_path / "r")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(write_pdfs(tmp_path / "p")),
                                      "--runs", str(tmp_path / "runs")], environ={})
    assert code == 2 and not mock.calls() and not console.asked
    assert KEY_ENV in console.text


def test_misspelled_setting_names_the_file_before_any_call(tmp_path):
    write_review(tmp_path / "r", extra_review="worker = 3\n")
    code, mock, console = review_cmd(["run", "--review", str(tmp_path / "r"), "--pdfs", str(write_pdfs(tmp_path / "p")),
                                      "--yes", "--runs", str(tmp_path / "runs")])
    assert code == 2 and not mock.calls()
    assert "review.toml" in console.text and "worker" in console.text


def test_dotenv_in_review_folder_supplies_the_key(tmp_path):
    review_dir = write_review(tmp_path / "r")
    (review_dir / ".env").write_text(f"{KEY_ENV}={DUMMY_KEY}\n")
    code, mock, console = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(write_pdfs(tmp_path / "p")),
                                      "--yes", "--runs", str(tmp_path / "runs")], environ={})
    assert code == 0 and mock.calls()[0]["authorization"] == "Bearer " + DUMMY_KEY


def test_run_prints_paths_and_a_typed_workbook_in_review_order(tmp_path, monkeypatch):
    write_review(tmp_path / "my_review")
    monkeypatch.chdir(tmp_path)
    code, mock, console = review_cmd(["run", "--review", "my_review", "--pdfs", str(write_pdfs(tmp_path / "pdfs"))])
    assert code == 0 and console.asked
    workbook = console.path_after("Workbook")
    saved = console.path_after("Saved batch")
    assert saved.startswith(str((tmp_path / "review-runs" / "batches").resolve()))
    sheet = load_workbook(workbook)["Results"]
    assert [c.value for c in sheet[2]] == ["Paper", "Setting", "Enrollment", "Retention assessed?"]
    rows = list(sheet.iter_rows(min_row=3, values_only=True))
    assert [r[0] for r in rows] == ["alpha.pdf", "beta.pdf"]
    assert rows[0][2] == 120 and rows[0][3] == "Yes"
    assert {"Results", "Evidence", "Run status"} <= set(load_workbook(workbook).sheetnames)


def test_a_new_field_flows_to_a_new_batch_and_the_old_workbook_keeps_its_columns(tmp_path):
    review_dir = write_review(tmp_path / "r")
    pdfs = write_pdfs(tmp_path / "pdfs")
    runs = ["--runs", str(tmp_path / "runs")]
    _, _, first = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(pdfs), "--yes", *runs])
    old_batch = first.path_after("Saved batch")
    # Add a numeric field before the yes/no field.
    follow = (review_dir / "sections" / "follow_up.toml").read_text()
    head, tail = follow.split("[[fields]]", 1)
    (review_dir / "sections" / "follow_up.toml").write_text(head + LATEST_FOLLOW_UP.strip() + "\n\n[[fields]]" + tail)
    code, _, console = review_cmd(["show-prompt", "--review", str(review_dir), "follow_up"], environ={})
    assert "Use the latest reported follow-up, in weeks." in console.text
    code, mock, second = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(pdfs), "--yes", *runs])
    assert code == 0
    sent = next(c["body"] for c in mock.calls() if c["body"]["text"]["format"]["name"] == "answers_follow_up")
    keys = list(sent["text"]["format"]["schema"]["properties"]["fields"]["properties"])
    assert keys == ["latest_follow_up_weeks", "retention_assessed"]
    new_batch = second.path_after("Saved batch")
    answer = json.loads(open(f"{new_batch}/papers/p001/follow_up/answer.json").read())
    assert answer["fields"]["latest_follow_up_weeks"]["value"] == 120 and answer["fields"]["latest_follow_up_weeks"]["anchors"]
    new_sheet = load_workbook(second.path_after("Workbook"))["Results"]
    assert [c.value for c in new_sheet[2]] == ["Paper", "Setting", "Enrollment", "Latest follow-up (weeks)",
                                               "Retention assessed?"]
    code, _, again = review_cmd(["export", old_batch], environ={})
    old_sheet = load_workbook(again.path_after("Workbook"))["Results"]
    assert [c.value for c in old_sheet[2]] == ["Paper", "Setting", "Enrollment", "Retention assessed?"]


def test_endpoint_and_model_come_from_the_files(tmp_path):
    review_dir = write_review(tmp_path / "r", reasoning="high")
    pdfs = write_pdfs(tmp_path / "pdfs", ("alpha",))
    _, mock, _ = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(pdfs), "--yes",
                             "--runs", str(tmp_path / "runs")])
    first = mock.calls()[0]
    assert first["url"] == ENDPOINT and first["body"]["reasoning"] == {"effort": "high"}
    assert first["body"]["max_output_tokens"] == 4000
    write_review(review_dir, endpoint="https://other.example.test/api/v2/responses", model="other-model-2",
                 reasoning=None)
    _, mock, console = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(pdfs), "--yes",
                                   "--runs", str(tmp_path / "runs")])
    first = mock.calls()[0]
    assert first["url"] == "https://other.example.test/api/v2/responses"
    assert first["body"]["model"] == "other-model-2" and "reasoning" not in first["body"]
    saved = console.path_after("Saved batch")
    assert DUMMY_KEY not in all_text(saved) and DUMMY_KEY not in console.text


def test_resume_uses_the_saved_review_and_names_later_edits(tmp_path):
    review_dir = write_review(tmp_path / "r", workers=1)
    pdfs = write_pdfs(tmp_path / "pdfs", ("alpha",))
    mock = MockProvider()
    mock.script["extract"] = [None, lambda body: httpx.Response(503, json={})] * 1 + [
        lambda body: httpx.Response(503, json={})] * 2
    code, mock, console = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(pdfs), "--yes",
                                      "--runs", str(tmp_path / "runs")], mock=mock)
    assert code == 1 and "Run status" in console.text
    batch_dir = console.path_after("Saved batch")
    write_review(review_dir, model="edited-model", workers=1)
    code, again, console = review_cmd(["resume", "--review", str(review_dir), batch_dir, "--yes",
                                       "--runs", str(tmp_path / "runs")])
    assert code == 0
    assert "provider.model changed" in console.text
    assert len(again.calls()) == 1 and again.calls()[0]["body"]["model"] == "example-model-1"


def test_resume_does_not_resend_an_uncertain_call_unless_asked(tmp_path):
    review_dir = write_review(tmp_path / "r", workers=1)
    mock = MockProvider()
    mock.script["extract"] = [httpx.ReadTimeout("lost")]
    code, _, console = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(write_pdfs(tmp_path / "p", ("a",))),
                                   "--yes", "--runs", str(tmp_path / "runs")], mock=mock)
    assert code == 1
    batch_dir = console.path_after("Saved batch")
    code, quiet, console = review_cmd(["resume", batch_dir, "--runs", str(tmp_path / "runs")])
    assert code == 1 and not quiet.calls() and "may already have been charged" in console.text
    code, again, console = review_cmd(["resume", batch_dir, "--resend-uncertain", "--yes", "--runs", str(tmp_path / "runs")])
    assert code == 0 and len(again.calls()) == 1


def test_export_and_report_work_on_a_moved_batch(tmp_path):
    review_dir = write_review(tmp_path / "r", prices=(2.0, 8.0))
    _, _, console = review_cmd(["run", "--review", str(review_dir), "--pdfs", str(write_pdfs(tmp_path / "pdfs")),
                                "--yes", "--runs", str(tmp_path / "runs")])
    moved = tmp_path / "archive" / "batch"
    shutil.move(console.path_after("Saved batch"), moved)
    for gone in ("pdfs", "r", "runs"):
        shutil.rmtree(tmp_path / gone)
    code, mock, console = review_cmd(["export", str(moved), "--output", str(tmp_path / "out.xlsx")], environ={})
    assert code == 0 and not mock.calls() and (tmp_path / "out.xlsx").is_file()
    code, _, console = review_cmd(["report", str(moved), "--json"], environ={})
    value = json.loads(console.text)
    assert code == 0 and value["sections"] == {"answered": 4}
    assert value["cost"]["bases"] == ["configured_prices"] and value["cost"]["known_usd"] > 0
    code, _, console = review_cmd(["report", str(moved)], environ={})
    assert "study_design: 100%" in console.text


def test_bad_batch_path_is_a_plain_error(tmp_path):
    code, _, console = review_cmd(["report", str(tmp_path)], environ={})
    assert code == 2 and "not a batch folder" in console.text
