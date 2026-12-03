"""The review folder loader: one checked, JSON-safe definition, and plain errors naming file and setting."""
import json
from pathlib import Path
import shutil

import pytest

from review_pipeline import config
from review_pipeline.config import ReviewError, load_review

BLANK = Path(__file__).resolve().parents[1] / "examples" / "blank"


@pytest.fixture
def review(tmp_path):
    target = tmp_path / "my_review"
    shutil.copytree(BLANK, target)
    return target


def edit(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def problems(path):
    with pytest.raises(ReviewError) as caught:
        load_review(path)
    return caught.value.problems


def test_blank_starter_loads_as_one_json_safe_definition(review):
    loaded = load_review(review)
    assert json.loads(json.dumps(loaded)) == loaded
    assert set(loaded) == {"topic", "shared_rules", "sections", "provider", "routing", "workers"}
    assert [s["key"] for s in loaded["sections"]] == ["study_details", "outcomes"]
    assert set(loaded["provider"]) == {"endpoint", "model", "key_env", "reasoning_effort", "max_output_tokens",
                                       "input_per_million", "output_per_million"}
    assert set(loaded["routing"]) == {"mode", "threshold", "first_page", "figures", "fallback_threshold",
                                      "minimum_bytes"}
    section = loaded["sections"][0]
    assert set(section) == {"key", "title", "rules", "about", "threshold", "fields"}
    assert set(section["fields"][0]) == {"key", "heading", "type", "about", "rule", "when_missing", "max_words",
                                         "example"}
    assert {f["type"] for s in loaded["sections"] for f in s["fields"]} == {"text", "number", "yes_no"}
    assert load_review(review / "review.toml") == loaded


def test_section_order_and_field_order_follow_the_files(review):
    edit(review / "review.toml", 'sections = ["study_details", "outcomes"]', 'sections = ["outcomes", "study_details"]')
    loaded = load_review(review)
    assert [s["key"] for s in loaded["sections"]] == ["outcomes", "study_details"]
    assert [f["key"] for f in loaded["sections"][0]["fields"]] == ["follow_up_assessed", "main_finding"]


def test_defaults_fill_optional_settings(review):
    text = (review / "review.toml").read_text(encoding="utf-8")
    start = text.index("[routing]")
    (review / "review.toml").write_text(text[:start].replace("workers = 4\n", "")
                                        .replace('reasoning_effort = "low"\n', "")
                                        .replace("max_output_tokens = 16000\n", ""), encoding="utf-8")
    loaded = load_review(review)
    assert loaded["workers"] == config.DEFAULT_WORKERS
    assert loaded["routing"] == config.DEFAULT_ROUTING
    assert loaded["provider"]["reasoning_effort"] is None
    assert loaded["provider"]["max_output_tokens"] == config.DEFAULT_MAX_OUTPUT_TOKENS
    assert loaded["provider"]["input_per_million"] is None


@pytest.mark.parametrize("old,new,where,says", [
    ("workers = 4", "worker = 4", "review.toml: worker", "did you mean 'workers'"),
    ('key_env = "OPENAI_API_KEY"', 'key_envv = "OPENAI_API_KEY"', "review.toml: provider.key_envv", "unknown setting"),
    ("threshold = 0.40", "treshold = 0.40", "review.toml: routing.treshold", "did you mean 'threshold'"),
    ('mode = "jev"', 'mode = "jevv"', "review.toml: routing.mode", "did you mean 'jev'"),
    ("threshold = 0.40", "threshold = 1.5", "review.toml: routing.threshold", "between 0 and 1"),
    ("workers = 4", "workers = 0", "review.toml: workers", "at least 1"),
    ("workers = 4", 'workers = "4"', "review.toml: workers", "whole number"),
    ('reasoning_effort = "low"', 'reasoning_effort = "lowest"', "review.toml: provider.reasoning_effort", "one of"),
    ('endpoint = "https://api.openai.com/v1/responses"', 'endpoint = "api.openai.com"',
     "review.toml: provider.endpoint", "full https://"),
    ('key_env = "OPENAI_API_KEY"', 'key_env = "sk-live-abc 123"', "review.toml: provider.key_env", "NAME"),
    ('model = "gpt-5.4-mini"', "", "review.toml: provider.model", "missing"),
    ("# input_per_million = 0.75", "input_per_million = 0.75", "review.toml: provider.input_per_million",
     "both"),
    ('first_page = ["study_details"]', 'first_page = ["study_detail"]', "review.toml: routing.first_page",
     "did you mean 'study_details'"),
    ("fallback_threshold = 0.20", "fallback_threshold = 0.60", "review.toml: routing.fallback_threshold",
     "lower bar"),
])
def test_review_toml_errors_name_the_file_and_setting(review, old, new, where, says):
    edit(review / "review.toml", old, new)
    found = problems(review)
    assert any(where in p and says in p for p in found), found


@pytest.mark.parametrize("old,new,where,says", [
    ('title = "Outcomes"', 'titel = "Outcomes"', "outcomes.toml: titel", "did you mean 'title'"),
    ('key = "main_finding"', 'key = "follow_up_assessed"', "outcomes.toml: fields[1] (follow_up_assessed).key",
     "duplicate"),
    ('type = "yes_no"', 'type = "boolean"', "outcomes.toml: fields[0] (follow_up_assessed).type", "\"yes_no\""),
    ("example = true", 'example = "Yes"', "outcomes.toml: fields[0] (follow_up_assessed).example",
     "true or false"),
    ('rule = "One sentence', 'rul = "One sentence', "outcomes.toml: fields[1] (main_finding).rul",
     "did you mean 'rule'"),
    ('key = "main_finding"', 'key = "Main finding"', "outcomes.toml: fields[1] (Main finding).key", "lowercase"),
    ('about = "Results for', 'about = ""\n# "Results for', "outcomes.toml: fields[1] (main_finding).about",
     "empty"),
    ("max_words = 30", "max_words = 0", "outcomes.toml: fields[1] (main_finding).max_words", "at least 1"),
    ('title = "Outcomes"', 'title = "Outcomes"\nthreshold = 0.1', "outcomes.toml: threshold", "lower bar"),
])
def test_section_errors_name_the_file_and_setting(review, old, new, where, says):
    edit(review / "sections" / "outcomes.toml", old, new)
    found = problems(review)
    assert any(where in p and says in p for p in found), found


def test_a_section_needs_fields(review):
    (review / "sections" / "outcomes.toml").write_text('title = "Outcomes"\n', encoding="utf-8")
    assert any("outcomes.toml: fields: missing" in p for p in problems(review))
    (review / "sections" / "outcomes.toml").write_text('title = "Outcomes"\nfields = []\n', encoding="utf-8")
    assert any("outcomes.toml: fields: must be one or more" in p for p in problems(review))


def test_max_words_applies_only_to_text_fields(review):
    edit(review / "sections" / "study_details.toml", 'type = "number"', 'type = "number"\nmax_words = 3')
    assert any("participants).max_words" in p and "only to text" in p for p in problems(review))


def test_number_example_must_be_a_number(review):
    edit(review / "sections" / "study_details.toml", 'type = "number"', 'type = "number"\nexample = "120"')
    assert any("participants).example" in p and "a number" in p for p in problems(review))


def test_missing_and_unlisted_sections_are_errors(review):
    edit(review / "review.toml", 'sections = ["study_details", "outcomes"]',
         'sections = ["study_details", "outcome"]')
    found = problems(review)
    assert any("review.toml: sections" in p and "'outcome' has no file" in p and "did you mean 'outcomes'" in p
               for p in found)
    assert any(p.startswith(str(review / "sections" / "outcomes.toml")) and "not listed" in p for p in found)


def test_section_listed_twice_is_an_error(review):
    edit(review / "review.toml", '"study_details", "outcomes"]', '"study_details", "outcomes", "outcomes"]')
    assert any("listed twice" in p for p in problems(review))


def test_invalid_toml_names_the_file(review):
    (review / "sections" / "outcomes.toml").write_text('title = "Outcomes\n', encoding="utf-8")
    found = problems(review)
    assert any(str(review / "sections" / "outcomes.toml") in p and "not valid TOML" in p for p in found)


def test_missing_files_are_reported(review):
    (review / "shared_rules.md").unlink()
    shutil.rmtree(review / "sections")
    found = problems(review)
    assert any("shared_rules.md" in p and "not found" in p for p in found)
    assert any("sections" in p and "folder not found" in p for p in found)
    with pytest.raises(ReviewError):
        load_review(review / "nowhere")


def test_every_problem_is_reported_at_once(review):
    edit(review / "review.toml", "workers = 4", "worker = 4")
    edit(review / "sections" / "outcomes.toml", 'title = "Outcomes"', 'titel = "Outcomes"')
    found = problems(review)
    assert len(found) >= 3  # worker, titel, missing title
    message = str(ReviewError(found))
    assert "no calls were made" in message


def test_pins_accept_true_for_every_section(review):
    edit(review / "review.toml", "figures = []", "figures = true")
    assert load_review(review)["routing"]["figures"] == ["study_details", "outcomes"]


def test_whole_mode_and_section_threshold(review):
    edit(review / "review.toml", 'mode = "jev"', 'mode = "whole"')
    edit(review / "sections" / "study_details.toml", "# threshold = 0.50", "threshold = 0.50")
    loaded = load_review(review)
    assert loaded["routing"]["mode"] == "whole"
    assert [s["threshold"] for s in loaded["sections"]] == [0.5, None]


def test_key_value_never_enters_the_definition(review, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret-value")
    loaded = load_review(review)
    assert "sk-test-secret-value" not in json.dumps(loaded)
    assert loaded["provider"]["key_env"] == "OPENAI_API_KEY"


def test_section_by_key_names_the_choices(review):
    loaded = load_review(review)
    assert config.section_by_key(loaded, "outcomes")["title"] == "Outcomes"
    with pytest.raises(ReviewError) as caught:
        config.section_by_key(loaded, "outcome")
    assert "did you mean 'outcomes'" in str(caught.value)
