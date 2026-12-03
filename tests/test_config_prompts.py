"""One renderer for the preview and the request, in the prescribed order, and a strict answer schema."""
from pathlib import Path
import json
import shutil

import pytest

from review_pipeline import prompts
from review_pipeline.config import load_review

BLANK = Path(__file__).resolve().parents[1] / "examples" / "blank"


@pytest.fixture
def review(tmp_path):
    target = tmp_path / "my_review"
    shutil.copytree(BLANK, target)
    return target


def test_instructions_follow_the_prescribed_order(review):
    loaded = load_review(review)
    text = prompts.instructions(loaded, "study_details")
    order = [prompts.RULE_GUIDANCE, loaded["topic"], loaded["shared_rules"], "# Section: Study details",
             "## Section rules", "Describe this study only", "## Fields", "- `setting`", "- `participants`",
             "## Word limits", "setting <= 15 words", "## Fictional formatting example", '"setting": "Kenya',
             prompts.ANSWER_FORMAT]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    assert text.endswith(prompts.ANSWER_FORMAT + "\n")


def test_fields_are_marked_as_rules_with_their_missing_guidance(review):
    text = prompts.instructions(load_review(review), "study_details")
    assert ('- `setting` (Setting; text): ***RULE***: "Give the country and the type of site, for example: '
            'Kenya, primary schools.\n  When missing: N/R when the paper does not say where the study took place."'
            in text)
    assert '- `participants` (Participants (N); number): ***RULE***: "The number of participants enrolled' in text


def test_researcher_text_reaches_the_instructions_unchanged(review):
    (review / "shared_rules.md").write_text("Rule A.\n\nRule B: keep *this* exactly.\n", encoding="utf-8")
    section = review / "sections" / "outcomes.toml"
    section.write_text(section.read_text(encoding="utf-8").replace(
        'about = "Passages', 'rules = """Line one.\nLine two."""\nabout = "Passages'), encoding="utf-8")
    text = prompts.instructions(load_review(review), "outcomes")
    assert "## Shared rules\n\nRule A.\n\nRule B: keep *this* exactly.\n\n" in text
    assert "## Section rules\n\nLine one.\nLine two.\n\n## Fields" in text


def test_relevance_descriptions_never_reach_the_extractor(review):
    loaded = load_review(review)
    for section in loaded["sections"]:
        text = prompts.instructions(loaded, section)
        assert section["about"] not in text
        for field in section["fields"]:
            assert field["about"] not in text


def test_optional_blocks_are_left_out_when_empty(review):
    (review / "shared_rules.md").write_text("", encoding="utf-8")
    text = prompts.instructions(load_review(review), "outcomes")
    assert "## Shared rules" not in text and "## Section rules" not in text
    section = review / "sections" / "outcomes.toml"
    raw = section.read_text(encoding="utf-8")
    section.write_text(raw.replace("max_words = 30\n", "").replace("example = true\n", "").replace(
        'example = "Reading scores improved more with tutoring than without at the end of the year."\n', ""),
        encoding="utf-8")
    text = prompts.instructions(load_review(review), "outcomes")
    assert "## Word limits" not in text and "## Fictional formatting example" not in text
    assert prompts.ANSWER_FORMAT in text


def test_example_block_uses_the_answer_types(review):
    text = prompts.instructions(load_review(review), "outcomes")
    block = text.split("## Fictional formatting example\n\n", 1)[1].split("\n\n## Answer format", 1)[0]
    example = json.loads(block.split("\n", 1)[1])
    assert example == {"follow_up_assessed": True,
                       "main_finding": "Reading scores improved more with tutoring than without at the end of the year."}


def test_answer_format_block_states_shape_citations_and_markers():
    block = prompts.ANSWER_FORMAT
    for words in ('{"fields": {...}}', "value", "status", "basis", "anchors", "note", "N/R", "N/A",
                  '<a id="...">', "true (Yes) or false (No)", "reported zero is the number 0"):
        assert words in block
    for basis in prompts.BASES:
        assert f'"{basis}"' in block


def walk(schema):
    yield schema
    for child in (schema.get("properties") or {}).values():
        yield from walk(child)
    if isinstance(schema.get("items"), dict):
        yield from walk(schema["items"])


def test_response_schema_is_strict_and_typed(review):
    loaded = load_review(review)
    for section in loaded["sections"]:
        schema = prompts.response_schema(section)
        for node in walk(schema):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert node["required"] == list(node["properties"])
        fields = schema["properties"]["fields"]["properties"]
        assert list(fields) == [f["key"] for f in section["fields"]]
        for field in section["fields"]:
            entry = fields[field["key"]]["properties"]
            assert entry["value"]["type"] == [prompts.VALUE_TYPES[field["type"]], "null"]
            assert entry["status"]["enum"] == ["reported", "not_reported", "not_applicable"]
            assert entry["anchors"] == {"type": "array", "items": {"type": "string"}}
    assert prompts.VALUE_TYPES == {"text": "string", "number": "number", "yes_no": "boolean"}


def test_a_new_field_flows_into_preview_and_schema_in_order(review):
    section = review / "sections" / "outcomes.toml"
    raw = section.read_text(encoding="utf-8")
    new = ('[[fields]]\nkey = "latest_follow_up_weeks"\nheading = "Latest follow-up (weeks)"\ntype = "number"\n'
           'about = "Timing of follow-up assessments."\nrule = "Use the latest reported follow-up, in weeks."\n\n')
    section.write_text(raw.replace("[[fields]]\n", new + "[[fields]]\n", 1), encoding="utf-8")
    loaded = load_review(review)
    keys = [f["key"] for f in loaded["sections"][1]["fields"]]
    assert keys == ["latest_follow_up_weeks", "follow_up_assessed", "main_finding"]
    text = prompts.instructions(loaded, "outcomes")
    assert text.index("`latest_follow_up_weeks`") < text.index("`follow_up_assessed`")
    schema = prompts.response_schema(loaded["sections"][1])
    assert schema["properties"]["fields"]["required"] == keys
    assert schema["properties"]["fields"]["properties"]["latest_follow_up_weeks"]["properties"]["value"]["type"] == [
        "number", "null"]


def test_section_may_be_given_by_key_or_dict(review):
    loaded = load_review(review)
    assert prompts.instructions(loaded, "outcomes") == prompts.instructions(loaded, loaded["sections"][1])


def test_blank_shared_rules_hold_only_rules_for_the_extractor():
    text = (BLANK / "shared_rules.md").read_text(encoding="utf-8").strip()
    assert all(line.startswith("- ") for line in text.splitlines()), "setup notes belong in review.toml comments"
    toml = (BLANK / "review.toml").read_text(encoding="utf-8")
    assert "# shared_rules.md holds the rules every section follows" in toml
    assert '# With only an extraction key, set mode = "whole".' in toml


def test_scope_statement_is_engine_text_from_counts_only():
    full = prompts.evidence_scope(full_paper=True, passages=1)
    assert full.startswith(prompts.SCOPE_HEADING) and full.endswith(prompts.EVIDENCE_HEADING + "\n\n")
    assert "the full parsed paper (1 passage, in reading order)" in full and "Figures:" not in full
    part = prompts.evidence_scope(full_paper=False, passages=3, share=0.4, figures_over_limit=2)
    assert "selected passages only (3 passages, about 40% of the paper's parsed text)" in part
    assert "2 figure images were not attached because the request's image limit was reached" in part
    assert "incomplete_scope" in part and "decide when silence means No or N/A" in part
