"""The meditation example against the pinned copy of the published release (commit 89181a6).

Every field rule the example did not change is the release's rule word for word; every change and
omission is listed in DIFFERENCES.md, and applying the listed changes to the release text gives the
example text exactly. Jev's descriptions are checked separately: they are never changed.
"""
import hashlib
import json
from pathlib import Path
import re
import shutil

import pytest

from review_pipeline import prompts, route
from review_pipeline.config import load_review

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "meditation_review"
BASELINE_PATH = EXAMPLE / "provenance" / "baseline_89181a6.json"
BASELINE_SHA256 = "c0ba6c2d0c19dc2631e7dea2799dadd7d3f37ff66ca87316f709a2d75a62b10a"
RELEASE = "89181a6a1da5e81b0988c58ef9189d5f15d9ac05"
TYPES = {"Count": "number", "Year": "number", "Presence": "yes_no"}


@pytest.fixture(scope="module")
def baseline():
    raw = BASELINE_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == BASELINE_SHA256, "the pinned release copy changed"
    data = json.loads(raw)
    assert data["release_commit"] == RELEASE
    return data


@pytest.fixture(scope="module")
def review():
    return load_review(EXAMPLE)


@pytest.fixture(scope="module")
def differences():
    return parse_differences((EXAMPLE / "DIFFERENCES.md").read_text(encoding="utf-8"))


def _quote_blocks(lines):
    """The '> ' quoted blocks of a change entry, in order."""
    blocks, current = [], None
    for line in lines + [""]:
        if line.startswith(">"):
            current = (current or []) + [line[2:] if line.startswith("> ") else line[1:]]
        elif current is not None:
            text = "\n".join(current).replace("&#32;", " ")
            blocks.append("" if text == "(nothing)" else text)
            current = None
    return blocks


def parse_differences(text):
    """{'omitted': {path}, 'fields': {path: [(part, was, new)]}, 'examples': {path},
    'shared': [(where, was, new)], 'sections': {key: [(was, new)]}}"""
    parts = re.split(r"^## ", text, flags=re.M)
    chapters = {p.split("\n", 1)[0].strip(): p.split("\n", 1)[1] if "\n" in p else "" for p in parts[1:]}
    result = {"omitted": set(re.findall(r"^- `([a-z0-9_.]+)`:", chapters["Omitted fields"], re.M)),
              "examples": set(re.findall(r"^- `([a-z0-9_.]+)`:", chapters["Changed examples"], re.M)),
              "fields": {}, "shared": [], "sections": {}}

    def entries(chapter, header):
        out = []
        for chunk in re.split(header, chapter, flags=re.M)[1:]:
            lines = chunk.split("\n")
            out.append((lines[0], lines[1:]))
        return out

    for head, lines in entries(chapters["Changed field rules"], r"^### "):
        path = head.strip("` ")
        changes = []
        for change in re.split(r"^(?=\*(?:rule|when_missing)\* — )", "\n".join(lines), flags=re.M)[1:]:
            part = change.split("*", 2)[1]
            was, new = _quote_blocks(change.split("\n"))
            changes.append((part, was, new))
        result["fields"][path] = changes
    for change in re.split(r"^(?=\*[^*\n]+\* — )", chapters["Shared rules"], flags=re.M)[1:]:
        where = change.split("*", 2)[1]
        was, new = _quote_blocks(change.split("\n"))
        result["shared"].append((where, was, new))
    for head, lines in entries(chapters["Section rules"], r"^### "):
        blocks = _quote_blocks(lines)
        result["sections"][head.strip("` ")] = list(zip(blocks[::2], blocks[1::2]))
    return result


def apply(text, changes):
    for was, new in changes:
        assert text.count(was) == 1, f"listed release text not found once: {was[:80]!r}"
        text = text.replace(was, new)
    return text


# ---------------------------------------------------------------------------------- structure
def test_all_fifteen_sections_in_release_order(baseline, review):
    assert [s["key"] for s in review["sections"]] == [s["key"] for s in baseline["sections"]]
    assert len(review["sections"]) == 15
    assert sum(len(s["fields"]) for s in review["sections"]) == 70


def test_omitted_fields_are_exactly_the_release_workflow_fields(baseline, review, differences):
    workflow = {s["key"] + "." + f["key"] for s in baseline["sections"] for f in s["fields"] if f["workflow"]}
    assert workflow == differences["omitted"] == {
        "study_characteristics.study_id", "study_characteristics.meets_inclusion_criteria",
        "other.extracted_by", "other.verification"}
    kept = {s["key"] + "." + f["key"] for s in review["sections"] for f in s["fields"]}
    release = {s["key"] + "." + f["key"] for s in baseline["sections"] for f in s["fields"]}
    assert kept == release - workflow


def pairs(baseline, review):
    by_key = {s["key"]: s for s in review["sections"]}
    for s in baseline["sections"]:
        fields = [f for f in s["fields"] if not f["workflow"]]
        assert [f["key"] for f in fields] == [f["key"] for f in by_key[s["key"]]["fields"]]
        for old, new in zip(fields, by_key[s["key"]]["fields"]):
            yield s["key"] + "." + old["key"], old, new


# ---------------------------------------------------------------------------------- extraction rules
def test_unchanged_field_rules_are_word_for_word(baseline, review, differences):
    verbatim = 0
    for path, old, new in pairs(baseline, review):
        changed = {part for part, _, _ in differences["fields"].get(path, [])}
        if "rule" not in changed:
            assert new["rule"] == old["definition"], path
            verbatim += 1
        if "when_missing" not in changed:
            assert new["when_missing"] == old["missingness"], path
    assert verbatim >= 55


def test_every_changed_rule_is_listed_and_accounted_for(baseline, review, differences):
    seen = set()
    for path, old, new in pairs(baseline, review):
        changes = differences["fields"].get(path, [])
        for part, source in (("rule", "definition"), ("when_missing", "missingness")):
            listed = [(was, now) for p, was, now in changes if p == part]
            if listed:
                seen.add(path)
                assert new[part] != old[source], f"{path}.{part} is listed as changed but is not"
                assert apply(old[source], listed) == new[part], f"{path}.{part} has an unlisted change"
    assert seen == set(differences["fields"])


def test_headings_types_limits_and_examples(baseline, review, differences):
    for path, old, new in pairs(baseline, review):
        assert new["heading"] == old["header"], path
        assert new["type"] == TYPES.get(old["type"], "text"), path
        assert new["max_words"] == old["max_words"], path
        if path in differences["examples"]:
            assert new["example"] != old["example"], path
        else:
            assert new["example"] == old["example"], path


def test_shared_rules_are_the_release_text_with_listed_changes(baseline, review, differences):
    r_changes = [(w, n) for where, w, n in differences["shared"] if where == "R1–R6"]
    common_changes = [(w, n) for where, w, n in differences["shared"] if where == "Extraction conventions"]
    terms = [n for where, w, n in differences["shared"] if where == "Terms"]
    assert len(r_changes) + len(common_changes) + len(terms) == len(differences["shared"])
    expected = ("### Recording conventions R1–R6 (cited by field rules)\n\n"
                + apply(baseline["recording_rules"], r_changes) + "\n\n### Extraction conventions\n\n"
                + apply(baseline["common"], common_changes).strip("\n") + "\n\n" + terms[0])
    assert review["shared_rules"] == expected


def test_section_rules_are_the_release_text_with_listed_changes(baseline, review, differences):
    by_key = {s["key"]: s for s in review["sections"]}
    for s in baseline["sections"]:
        changes = differences["sections"].get(s["key"], [])
        replaced = [(w, n) for w, n in changes if w and not w.startswith("(length block)")]
        appended = [n for w, n in changes if not w or w.startswith("(length block)")]
        text = apply(s["instructions"], replaced).strip("\n")
        for addition in appended:
            text = (text + "\n\n" + addition) if text else addition
        assert by_key[s["key"]]["rules"] == text, s["key"]
        if s["shapes"]:
            assert "Cell shapes:\n" + "\n".join("- " + line for line in s["shapes"]) in text


def test_r_labels_are_defined_in_the_shared_rules(review):
    texts = [review["shared_rules"]] + [s["rules"] for s in review["sections"]] + [
        f[k] for s in review["sections"] for f in s["fields"] for k in ("rule", "when_missing")]
    used = set(re.findall(r"\bR([1-6])\b", "\n".join(texts)))
    assert used
    for label in used:
        assert f"**R{label} —" in review["shared_rules"]


FORBIDDEN = re.compile(r"Python|visual_anchors|comparator_slots|assessed_scope|assessment_role|mean_differences|"
                       r"arm_accounting property|JSON null|null while|\['|Golden|pipeline/|docs/|basis=derived|"
                       r"ASSESSED_SCOPE_LABEL|calculation must|female_percentage|female_from_male|baseline_sum")


def test_extraction_text_promises_nothing_the_engine_does_not_do(review):
    texts = {"shared_rules.md": review["shared_rules"]}
    for s in review["sections"]:
        texts[s["key"] + ".rules"] = s["rules"]
        for f in s["fields"]:
            texts[f"{s['key']}.{f['key']}.rule"] = f["rule"]
            texts[f"{s['key']}.{f['key']}.when_missing"] = f["when_missing"]
    found = {where: m.group(0) for where, text in texts.items() if (m := FORBIDDEN.search(text))}
    assert found == {}


# ---------------------------------------------------------------------------------- Jev (relevance)
def test_field_descriptions_are_the_frozen_ones_jev_ran_with(baseline, review):
    for path, old, new in pairs(baseline, review):
        assert new["about"] == old["jev_definition"] + " Missingness: " + old["jev_missingness"], path


def test_jev_definition_is_the_one_the_release_ran_with(baseline, review):
    by_key = {s["key"]: s for s in review["sections"]}
    for s in baseline["sections"]:
        assert hashlib.sha256(s["jev_definition"].encode()).hexdigest() == s["jev_definition_sha256"]
        built = route.jev_definition(by_key[s["key"]])
        assert built == s["jev_definition"], s["key"]


def test_extraction_rules_never_reach_jev(review):
    for section in review["sections"]:
        definition = route.jev_definition(section)
        if section["rules"]:
            assert section["rules"] not in definition
        for field in section["fields"]:
            if field["rule"] not in field["about"]:
                assert field["rule"] not in definition


def test_thresholds_and_pins_match_the_release(review):
    routing = review["routing"]
    assert (routing["mode"], routing["threshold"], routing["fallback_threshold"], routing["minimum_bytes"]) == (
        "jev", 0.40, 0.20, 1500)
    assert routing["first_page"] == ["study_characteristics"]
    assert routing["figures"] == ["participant_characteristics", "other"]
    assert {s["key"]: s["threshold"] for s in review["sections"] if s["threshold"] is not None} == {
        "study_characteristics": 0.50, "meditation_group": 0.25, "control_group": 0.25, "other": 0.50}


# ---------------------------------------------------------------------------------- usable on its own
def test_example_works_copied_without_provenance(tmp_path):
    target = tmp_path / "meditation"
    shutil.copytree(EXAMPLE, target, ignore=shutil.ignore_patterns("provenance"))
    copied = load_review(target)
    assert copied == load_review(EXAMPLE)
    for section in copied["sections"]:
        text = prompts.instructions(copied, section)
        assert text.endswith(prompts.ANSWER_FORMAT + "\n")
        schema = prompts.response_schema(section)
        assert schema["properties"]["fields"]["required"] == [f["key"] for f in section["fields"]]


def test_example_files_hold_no_private_data():
    pattern = re.compile(r"/Users/|@gmail|@[a-z0-9-]+\.(?:com|org|edu)\b|sk-[A-Za-z0-9]{8}|AI_GATEWAY_API_KEY\s*=\s*\S")
    for path in sorted(EXAMPLE.rglob("*")):
        if path.is_file() and path.suffix in {".toml", ".md", ".json", ".py"}:
            text = path.read_text(encoding="utf-8")
            assert not pattern.search(text), path
            assert "key_env" not in text or path.name == "review.toml" or path.suffix == ".py"


# ---------------------------------------------------------------------------------- disclosed differences
def test_wrapper_settings_and_types_are_disclosed(baseline):
    text = (EXAMPLE / "DIFFERENCES.md").read_text(encoding="utf-8")
    wrapper = baseline["wrapper"]
    quotes = _quote_blocks(text.splitlines())
    for quoted in (wrapper["rule_guidance"], wrapper["scope_full"], wrapper["scope_selected"], wrapper["user_prompt"]):
        assert quoted.strip() in quotes
    assert baseline["temperature"] == 0
    assert "The release sent temperature 0 on every extraction request." in text
    assert "provider's default applies" in text
    assert "`Count` and `Year` become `number`; `Presence` becomes `yes_no`;" in text
    assert "**Rule guidance and R1–R6.**" in text and "**Request wrapper and evidence scope.**" in text


def test_release_scope_terms_are_defined_for_the_general_request(review):
    shared = review["shared_rules"]
    for term in ("The supplied export", "lean packet", "selected sections are the selected passages",
                 "evidence scope statement"):
        assert term in shared
