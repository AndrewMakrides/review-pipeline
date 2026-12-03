"""What one extraction request says about its own evidence, checked on the request actually sent.

Offline: a mock provider captures the outgoing bodies. The system message stays the exact
``show-prompt`` text for every paper; the engine's scope statement opens the user message.
"""
import json

import httpx

from review_pipeline import batch, cli, config, pdf_parse, prompts, provider, route
from batch_fixtures import (DUMMY_JEV_KEY, DUMMY_KEY, MockProvider, fake_parse, make_document, responses_envelope,
                            write_pdfs, write_review)

KEYS = {"extraction": DUMMY_KEY, "jev": DUMMY_JEV_KEY}


def _sent(tmp_path, mode, mock=None):
    review_dir = write_review(tmp_path / f"review-{mode}", mode=mode, workers=1)
    review = config.load_review(review_dir)
    batch_dir = batch.prepare(review, pdf_dir=write_pdfs(tmp_path / "pdfs", ("alpha",)), root=tmp_path / "runs",
                              review_dir=review_dir, parse=fake_parse, out=lambda *_: None)
    mock = mock or MockProvider()
    batch.execute(batch_dir, http=provider.Http(transport=mock.transport()), keys=KEYS,
                  cache_dir=tmp_path / "runs" / "cache", sleep=lambda s: None, out=lambda *_: None)
    return review, review_dir, batch_dir, [c["body"] for c in mock.calls("extract")]


def _user_text(body):
    return "".join(p["text"] for p in body["input"][1]["content"] if p["type"] == "input_text")


def test_whole_mode_requests_say_full_paper_and_ask_not_to_store(tmp_path):
    review, _, batch_dir, bodies = _sent(tmp_path, "whole")
    assert len(bodies) == 2
    document = json.loads((batch_dir / "papers" / "p001" / "document.json").read_text())
    for body in bodies:
        assert body["store"] is False
        assert "temperature" not in body                      # the provider's default applies
        section = next(s for s in review["sections"] if body["text"]["format"]["name"] == "answers_" + s["key"])
        assert body["input"][0]["content"] == prompts.instructions(review, section)
        text = _user_text(body)
        assert text.startswith(prompts.SCOPE_HEADING)
        assert f"the full parsed paper ({len(document['blocks'])} passages" in text
        assert "selected passages" not in text and "incomplete_scope" in text
        assert text.index(prompts.EVIDENCE_HEADING) < text.index(document["blocks"][0]["anchor"])
    saved = json.loads((batch_dir / "papers" / "p001" / "study_design" / "request.json").read_text())
    assert saved["store"] is False and saved in bodies


def test_jev_mode_requests_say_selected_passages_and_ask_not_to_store(tmp_path):
    review, _, batch_dir, bodies = _sent(tmp_path, "jev")
    assert len(bodies) == 2
    for body in bodies:
        assert body["store"] is False
        text = _user_text(body)
        assert text.startswith(prompts.SCOPE_HEADING)
        assert "Scope: selected passages only" in text and "was not supplied and was not checked" in text
        assert "basis incomplete_scope when relevant evidence may be in what was not supplied" in text
        assert "full parsed paper" not in text
        section = next(s for s in review["sections"] if body["text"]["format"]["name"] == "answers_" + s["key"])
        assert body["input"][0]["content"] == prompts.instructions(review, section)


def test_the_low_effort_retry_also_asks_not_to_store(tmp_path):
    mock = MockProvider()
    mock.script["extract"] = [lambda body: httpx.Response(200, json=responses_envelope(body, {}, status="incomplete"))]
    _, _, _, bodies = _sent(tmp_path, "whole", mock)
    assert [b["reasoning"]["effort"] for b in bodies[:2]] == ["medium", "low"]
    assert all(b["store"] is False for b in bodies)


def test_show_prompt_is_the_sent_system_message_and_holds_no_paper_or_scope_text(tmp_path, monkeypatch):
    review, review_dir, batch_dir, bodies = _sent(tmp_path, "jev")
    printed = []
    assert cli.main(["show-prompt", "--review", str(review_dir), "study_design"], out=printed.append, environ={}) == 0
    shown = printed[0]
    sent = next(b for b in bodies if b["text"]["format"]["name"] == "answers_study_design")
    assert sent["input"][0]["content"] == shown
    document = json.loads((batch_dir / "papers" / "p001" / "document.json").read_text())
    assert not any(b["anchor"] in shown for b in document["blocks"])
    assert prompts.SCOPE_HEADING not in shown and "Scope:" not in shown


def test_selection_gives_the_share_sent_and_a_full_selection_reads_as_the_full_paper(tmp_path):
    review = config.load_review(write_review(tmp_path / "r", mode="jev"))
    section = review["sections"][0]
    blocks = make_document("alpha")["blocks"]
    part = {"selected_bytes": 40, "document_bytes": 160, "share_sent": 0.25}
    text = _user_text(batch.extraction_request(review, section, blocks[:2], selection=part))
    assert "selected passages only (2 passages, about 25% of the paper's parsed text)" in text
    whole = {"selected_bytes": 160, "document_bytes": 160, "share_sent": 1.0}
    text = _user_text(batch.extraction_request(review, section, blocks, selection=whole))
    assert "the full parsed paper (6 passages" in text


def _figure_block(index, page, *, pixels=True):
    anchor = f"source-fig{index}"
    path = f"figures/p{page}-{index}.png"
    figure = {"path": path, "data_url": "data:image/png;base64,AAAA", "bytes": 4} if pixels else None
    text = f'<a id="{anchor}"></a>\n\n' + pdf_parse.figure_link(page, path) + f"\n\nFigure {index}. Caption."
    if not pixels:
        text = f'<a id="{anchor}"></a>\n\nFigure {index}. Caption (pixels unavailable).'
    return {"id": f"block-f{index}", "index": index, "anchor": anchor, "kind": "picture", "text": text,
            "page": page, "pages": [page], "figure": figure}


def test_scope_counts_attached_omitted_and_imageless_figures(tmp_path, monkeypatch):
    review = config.load_review(write_review(tmp_path / "r", mode="whole"))
    monkeypatch.setattr(route, "MAX_REQUEST_FIGURES", 1)
    blocks = [_figure_block(0, 1), _figure_block(1, 1), _figure_block(2, 2, pixels=False)]
    body = batch.extraction_request(review, review["sections"][0], blocks)
    text = _user_text(body)
    assert ("Figures: 1 figure image attached, each right after its image link; 1 figure image was not "
            "attached because the request's image limit was reached (its link line says so); 1 figure has no image in "
            "the parse, so only its supplied text is available.") in text
    assert sum(p["type"] == "input_image" for p in body["input"][1]["content"]) == 1


def test_no_figures_means_no_figure_line(tmp_path):
    review = config.load_review(write_review(tmp_path / "r", mode="whole"))
    text = _user_text(batch.extraction_request(review, review["sections"][0], make_document("a")["blocks"]))
    assert "Figures:" not in text
