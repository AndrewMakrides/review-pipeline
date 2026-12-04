# Research review pipeline

Bring a folder of research PDFs and define the fields you want in Excel. The pipeline parses each paper locally, sends evidence to the extraction model you choose, and saves the answers and their source references. Your review lives in text files.

It was built for systematic reviews, where the same questions are asked of every paper. The workbook is a first pass, not a finished extraction: check each answer against its cited passage before you rely on it.

A short paper explains how the pipeline works, how its rules were built and what the original study pipeline did on a 460-paper review. [Read the paper](paper/pipeline_paper.ipynb)

## Start a review

If you are setting this up with a coding assistant, follow the [guided setup](AGENTS.md) from choosing your columns through checking your first workbook.

Clone the repository, install the command in a Python 3.12 virtual environment and copy the two-section starter.

```sh
git clone https://github.com/AndrewMakrides/review-pipeline.git
cd review-pipeline
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
cp -R examples/blank my_review
```

From an installed wheel, the same starter is under `$VIRTUAL_ENV/share/review-pipeline/examples/blank`. Edit your copy. The separate meditation example shows a larger review. [Blank starter](examples/blank/review.toml) · [Adapted meditation review](examples/meditation_review/DIFFERENCES.md)

| Your choice | Where to edit |
|---|---|
| Topic, section order, extraction endpoint and model | `my_review/review.toml` |
| Rules that apply to every answer | `my_review/shared_rules.md` |
| Section instructions, workbook headings, field types and answer rules | The corresponding file in `my_review/sections/` |
| Passages Jev should consider relevant | Each section's relevance note and each field's `about` description |

For an **Enrollment** column, `about` could say “Passages giving pupil counts at enrollment, completion or analysis.” The extraction `rule` could say “Record the number enrolled before withdrawals.” They can point to the same sentence in the paper and serve different purposes. A new field in the section file supplies a new answer in the response schema and a new workbook column.

Build a **Golden Data Set**: papers whose rows a reviewer extracted by hand or checked against the paper. Start with a few that test a distinction and build up to about 30, varied enough to cover the cases your review will meet. Use it to decide what each field means, what evidence supports an answer, and how the extractor should handle exceptions. Keep those rows to test later prompt changes. [Design prompts with a Golden Data Set](docs/GOLDEN_SET.md)

Preview the starter’s study details section. For your own section, use its filename without `.toml`. This command works before you supply an API key.

```sh
review show-prompt --review my_review study_details
```

## Run your PDFs

### Choose an extraction host

You can use a provider directly, a gateway, or your own compatible endpoint. In the existing `[provider]` section of your review's `review.toml`, set all three values from one row.

| Extraction host | `endpoint` | `model` | `key_env` |
|---|---|---|---|
| OpenAI directly | `https://api.openai.com/v1/responses` | `gpt-5.4-mini` | `OPENAI_API_KEY` |
| Nebius Token Factory | `https://api.tokenfactory.nebius.com/v1/responses` | `deepseek-ai/DeepSeek-V4.1-Flash-1017` | `NEBIUS_API_KEY` |
| OpenRouter gateway | `https://openrouter.ai/api/v1/responses` | `openai/gpt-5.4-mini` | `OPENROUTER_API_KEY` |

The endpoint must accept the Responses API with strict JSON schemas and image inputs when figures are attached. Use your host's full HTTPS Responses URL, its exact model ID, and the name of the environment variable holding **that host's key**. Set the key value in your shell or local `.env`. On switching hosts, update or remove any configured prices and choose a reasoning effort the new model supports. Every extraction request sets `store: false`; the provider's own policy governs retention. [OpenAI model capabilities](https://developers.openai.com/api/docs/models/gpt-5.4-mini) · [OpenRouter Responses API](https://openrouter.ai/docs/api/reference/responses/overview)

Nebius Token Factory hosted DeepSeek V4.1 Flash for 425 of the meditation review’s 460 papers, until the original model was retired. Its successor, Flash-1017, matched 78 of 90 structured reference answers on the six-paper comparison where the original matched all 90. The team switched to Qwen. The Nebius row shows how to connect to Token Factory. Pilot a new model against your own checked papers. [Nebius model card](https://nebius.com/models/deepseek-ai/DeepSeek-V4.1-Flash-1017) · [Study results and model comparison](https://github.com/AndrewMakrides/SR-AI-Pipeline/blob/public-release-2026-12-03b/docs/RESULTS.md#why-extraction-moved-from-deepseek-to-qwen)

OpenRouter can route GPT-5.4 mini to OpenAI or Azure. Check the upstream providers and data settings in your OpenRouter account before sending papers. [OpenRouter providers for this model](https://openrouter.ai/openai/gpt-5.4-mini/providers)

In whole-paper mode the extraction endpoint receives the full parsed paper. In Jev mode, Vercel AI Gateway receives parsed text blocks for relevance scoring and the extraction endpoint receives selected evidence. A higher threshold requires a higher score for a passage to qualify. Page and figure pins can preserve material regardless of its score. Jev mode also uses `AI_GATEWAY_API_KEY`; with only an extraction key, set `mode = "whole"` under `[routing]` in `review.toml`. Each request opens with the engine's statement of its scope (the full parsed paper or selected passages, and which figure images are attached), so the model can tell an unreported value from one that may sit in text it was not sent.

```sh
review run --review my_review --pdfs /path/to/papers
```

A run or resume locks its batch folder so two processes cannot send work for the same batch at once. The lock supports macOS, Linux and Windows. The shell commands above use macOS or Linux syntax.

### Jev scoring limits for large papers

**Pilot one of your densest papers first.** Jev scores all parsed passages together in one request per paper and review section. A short PDF with large tables can produce more text than a long article. Five PDFs exceeded the scoring limit in the original meditation review. PDF size on disk and page count are poor predictors. [Original review limitations](https://github.com/AndrewMakrides/SR-AI-Pipeline/blob/public-release-2026-12-03b/docs/LIMITATIONS.md#papers-that-never-reached-extraction)

The pipeline checks the request locally and automatically tries long-context mode when needed. In that mode, the full request and the shared text plus the largest question must each fit within **262,000 bytes**, including framing. [Size calculation](src/review_pipeline/route.py)

- **Message contains `too long for one Jev request`.** Before approval, the plan names the affected paper and section and excludes both its scoring and extraction calls. Other work can proceed. Resume skips these failed sections. Changing a threshold cannot shrink the scoring request because thresholds apply afterward. Copy your review folder, set `mode = "whole"` under `[routing]` in the copy's `review.toml`, and start a new batch with only the affected PDFs. Check that your extractor can accept the full parsed paper and attached figures, then review the estimate. If it also exceeds the extractor's limits, choose a compatible endpoint with more capacity or review the paper manually.
- **The status says `no passages were selected`, or a passage you expected is missing.** Check that the parser recovered the passage. If Jev scored the paper but the passage was left out, stay in Jev mode and lower the section threshold, pin the relevant first page or figures, or revise the field's `about` so that it describes that kind of passage. Start a new batch. With the same parsed paper, evidence descriptions and cache, changing a threshold or pin reuses Jev's scores; editing `about` makes Jev score that section again.

Each new batch writes its own `results.xlsx`. When combining results, carry over the recovered cells for the affected papers. A whole-paper rerun extracts every section in the copied review, including any already completed, so check for repeat charges.

### Figures, images and what the models read

Jev receives text only: parsed text blocks, with figure captions and image links as text. The extraction model also receives figure images. Each selected figure whose image was kept is attached as an image next to its caption, up to 20 images and 30 MB per request. Your extraction model must accept image inputs whenever a paper has figures in the selected evidence; in whole-paper mode that is any paper with figures. There is no switch that turns images off. The figure pin decides whether a section's figures are kept in its selected evidence; it does not control whether selected figures are sent as images.

Text, tables and captions come from the PDF's text layer and OCR, not from reading the image. A number shown only inside a chart reaches the extractor only through the attached image. A figure with no kept image (too large, unusable crop, or past the paper's limit of kept figures) is sent as its caption with a note saying why. A figure past the request's image limit is sent as caption and link text only. A passage that runs across pages is sent once, under the page it starts on. Pages the parser could not read are missing from both models' input.

**Run status** and `review report` show, for each paper, a partial parse, missing PDF pages and the parser's warnings, and, for each section, how many figure images were sent, which figures were left out and on which PDF pages, and which had no image. Check those figures and pages in the PDF itself.

The first local parse downloads public parser weights if needed. Before you approve a run or resume, the command shows the expected calls and the maximum number of attempts, including retries. Dollar estimates cover text for one attempt and for all allowed attempts. Image charges are separate. Work without configured or known prices is marked *unpriced*. The command prints the saved batch path under `./review-runs/batches/` and the path to its `results.xlsx`.

## Read and recover a batch

The **Results** sheet groups your columns by section. **Evidence** gives each answer’s cited passages, note and flags. **Run status** explains failed or skipped work. A PDF with the same file content as another in the folder is skipped and listed there; the same paper saved as a different file is not detected. A reported zero or “No” is a value. `N/R` means the information was unreported in the supplied evidence, and `N/A` means the field was inapplicable. For a failed call, use the status sheet to investigate the blank. Read the source for any flagged citation. A reported answer that was only whitespace is left blank and flagged as unreadable; the other fields of that answer are kept.

Every text cell is stored as plain text, so an answer starting with `=` or reading `#N/A` stays text. A shaded cell with a comment was changed to fit the workbook: characters a workbook cannot store become U+FFFD (`�`), text past Excel's 32,767-character cell limit is cut with a marker, and a whole number with more than 15 digits is shown as text. The batch folder keeps every answer exactly as the model sent it.

Use the saved batch path printed by the run in place of `BATCH`.

```sh
review report BATCH
review export BATCH
review resume --review my_review BATCH
```

Report and export read the saved batch offline. Resume uses that batch's original instructions. To apply edited rules, start a new run on the PDFs. A saved Jev classification can be reused when the evidence definition and source stay the same.

After a credential or quota error, fix the account issue and resume. An interrupted call may already have been charged. To send it again, add `--resend-uncertain` to the resume command and review the new estimate. If the endpoint or model is wrong, start a new run with the corrected settings. A request that exceeds the endpoint's size limit fails for that section and other papers continue. The status sheet also records refusals and exhausted output limits so you can decide whether to start a new run with different settings.

The engine does not check arithmetic or agreement between fields, and it does not decide whether a paper meets your inclusion criteria. The original study did both with code written for its own fields.

The [published meditation pipeline](https://github.com/AndrewMakrides/SR-AI-Pipeline/tree/public-release-2026-12-03b) records the system used in the original study. This repository lets each researcher define their own review. [MIT license](LICENSE)
