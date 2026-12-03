"""The blank starter: usable from a copy outside the checkout, before any key exists."""
from pathlib import Path
import os
import re
import shutil

import pytest

from review_pipeline import cli, prompts
from review_pipeline.config import FIELD_TYPES, load_review

BLANK = Path(__file__).resolve().parents[1] / "examples" / "blank"


@pytest.fixture
def copy(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "my_review"
    shutil.copytree(BLANK, target)
    monkeypatch.chdir(tmp_path / "elsewhere")
    for name in list(os.environ):
        if name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    return target


def test_starter_has_two_sections_and_every_field_type(copy):
    review = load_review(copy)
    assert len(review["sections"]) == 2
    assert {f["type"] for s in review["sections"] for f in s["fields"]} == set(FIELD_TYPES)


def test_starter_documents_every_setting_name():
    text = "\n".join(p.read_text(encoding="utf-8") for p in BLANK.rglob("*.toml"))
    for name in ("topic", "sections", "workers", "endpoint", "model", "key_env", "reasoning_effort",
                 "max_output_tokens", "input_per_million", "output_per_million", "mode", "threshold",
                 "first_page", "figures", "fallback_threshold", "minimum_bytes", "title", "about", "rules",
                 "key", "heading", "type", "rule", "when_missing", "max_words", "example"):
        assert re.search(r"(?m)^#?\s*" + name + r"\s*=", text), name


def test_show_prompt_prints_the_request_instructions_without_credentials(copy):
    printed = []
    assert cli.main(["show-prompt", "--review", "my_review", "outcomes"], out=printed.append, environ={}) == 0
    review = load_review(copy)
    assert printed == [prompts.instructions(review, "outcomes")]
    assert "API_KEY" not in printed[0]
