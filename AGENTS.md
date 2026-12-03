# Set up a researcher's first review

Open this repository in your coding assistant and ask: “Help me set up a review of [topic]. I want one row per paper and columns for [fields]. Show me what the models will receive before we run it.”

If you are the assistant, use the researcher's existing review folder when they have one. For a new review, work in a copy of the blank starter. Everything a researcher needs to customize lives in that folder.

## 1. Agree on the workbook

Find out the review question, the PDF folder, and the headings the researcher wants in Excel. For each ambiguous column, ask what a reviewer would record. For example, does “sample size” mean people enrolled or people who completed the study? If the researcher has a Golden Data Set, use its schema and checked rows to draft the field definitions and resolve edge cases with them. Write the general decision into the prompt and use fictional examples. Keep the checked rows for comparison. If the researcher is starting from scratch, draft the columns in the intended order and use the pilot to start the set.

## 2. Install and copy the starter

Start in the cloned repository with **Python 3.12**. If you still need the clone command, see [Start a review](README.md#start-a-review). Use the commands for your shell. Copy the starter only when creating a new review, choosing an unused folder name.

**macOS or Linux**

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
cp -R examples/blank my_review
```

**Windows PowerShell** (use the virtual environment for this terminal session)

```powershell
py -3.12 -m venv .venv
$env:Path = "$PWD\.venv\Scripts;$env:Path"
python -m pip install .
Copy-Item -Recurse examples/blank my_review
```

Run `review --help` in the same terminal. It should list `run`, `resume`, `export`, `report` and `show-prompt`. Stay in the same working directory for later commands so batches and cached Jev scores share one `review-runs/` folder. Substitute your review folder's name wherever you see `my_review`.

## 3. Write the review and its prompts

| In your review folder | What to edit |
|---|---|
| `review.toml` | Set the topic and ordered `sections` list. Each name must match one filename in `sections/`, without `.toml`. If you rename a section, update any first-page or figure pins that name it. |
| `shared_rules.md` | Write instructions the extractor should follow for every section, such as preserving the paper's units. Everything in this file goes into the prompt. |
| `sections/<name>.toml` | Set the section title, its evidence description (`about`) and any section-wide extraction `rules`. Add one `[[fields]]` entry per column, in workbook order. Give it a unique `key` within the section, a `heading`, a `type` (`text`, `number` or `yes_no`), an `about` and a `rule`. |

**Jev decides which passages the extractor sees.** Write `about` to describe *evidence worth reading*. Write `rule` to say *what goes in the cell*. For example, Jev can look for counts of people enrolled, completing or analyzed. If a passage says “120 enrolled and 98 completed,” a rule asking for enrollment before withdrawals calls for **120**. A rule asking for completers calls for **98**. On the same paper, changing only the answer rule can reuse saved Jev scores. Changing `about` asks Jev to score that section again. [Annotated starter field](examples/blank/sections/study_details.toml)

Use descriptive section filenames and field keys, starting with a lowercase letter and using lowercase letters, digits or underscores. Check that the starter topic and shared rules suit your study. A field can specify `when_missing` for `N/R` (not reported) or `N/A` (not applicable), a fictional `example`, and a `max_words` limit for text.

## 4. Choose where paper evidence goes

Ask which host should receive the extraction evidence. In `review.toml`, set the `[provider]` endpoint, model and `key_env` together. The [extraction host examples](README.md#choose-an-extraction-host) cover OpenAI, Nebius Token Factory and OpenRouter. For another host, use its HTTPS Responses endpoint and a model with strict JSON schema support. Remove `reasoning_effort` if the model doesn't support it. Selected figures with available images go to this host, so choose an image-capable model when needed. [Figure handling](README.md#figures-images-and-what-the-models-read)

| `[routing]` choice | Who receives the evidence | Credentials |
|---|---|---|
| `mode = "whole"` | The extractor receives the full parsed paper for each section. | Extraction key only |
| `mode = "jev"` (starter default) | Jev on Vercel AI Gateway scores parsed text for each section. The extractor receives selected passages and their available figures. A higher threshold selects more strictly. Pins and fallback rules can retain additional evidence. | Extraction key and `AI_GATEWAY_API_KEY` |

Have the researcher enter key **values** locally in their environment or in `my_review/.env`, one entry per line, for example `OPENAI_API_KEY=your-key-here`. Only the variable **name** belongs in `review.toml`. The assistant can diagnose a missing key from the variable name the CLI reports. Keep `.env` out of chat and Git, including when the review folder is outside this clone.

If the researcher knows the provider's prices, set both `input_per_million` and `output_per_million` in USD per million tokens. Otherwise the extraction estimate is *unpriced*.

## 5. Preview before spending

Both previews below work without PDFs or credentials. Replace `study_details` with a section filename without `.toml`.

```sh
review show-prompt --review my_review study_details
```

This validates the whole review folder, then prints the extractor's instructions for one section. Fix any named file or setting and rerun it. Check each section's fields and rules with the researcher. To see Jev's relevance definition, run this read-only command in the same terminal. Inside the quotes, use your review folder and section name. Windows paths here can use forward slashes.

```sh
python -c "from review_pipeline.config import load_review, section_by_key; from review_pipeline.route import jev_definition; print(jev_definition(section_by_key(load_review('my_review'), 'study_details')))"
```

## 6. Run one paper and check the result

Put one representative PDF directly in a pilot folder. If the collection includes dense tables or long appendices, choose one of those papers to test whether Jev can score it. Replace the example path below with that folder. The first local parse may download public parser weights. The command then shows which services will receive evidence, how many calls and retries are possible, and the estimated text cost. Image charges are separate.

```sh
review run --review my_review --pdfs "/path/to/pilot"
```

If the plan flags a paper as too long for Jev, show the researcher which sections cannot run. Use the [large-paper instructions](README.md#jev-scoring-limits-for-large-papers) to plan a separate whole-paper batch and check the extractor's capacity and cost.

In the researcher's terminal, answer `y` at `Send these calls? [y/N]` to approve, or press **Enter** to decline. **If the assistant is running the command**, leave off `--yes` and let the first prompt decline. Show the researcher the plan. Only after they approve it, run `review resume --review my_review "BATCH" --yes` on that **same batch**, replacing `BATCH` with the path printed beside `Batch:`. For a setup-only request, hand over the review folder and verified previews.

Open `results.xlsx` in the printed batch folder. Check each **Results** column against the pilot PDF using **Evidence** for cited passage IDs and notes. Check **Run status** for failed calls, missing pages or omitted figures. Keep the batch folder private because it contains paper text.

For a surprising answer, look at the affected section's saved `request.json` to see the evidence the extractor actually received. If the passage was sent, revisit the field's `rule`. If the passage was parsed but left out, revisit `about`, the threshold or a pin. For missing pages, inspect the source PDF first.

Save the schema version and reviewer-checked pilot rows as the start of the Golden Data Set, and build it up to about 30 varied papers. For each cell, record the supporting source and expected format. Also note how reviewers resolved disputed cells and which rows began as pipeline output. Turn that decision into a rule that also works on another paper, then compare the answers from the revised prompts with those same rows. [Using the Golden Data Set to design prompts](docs/GOLDEN_SET.md)

Once the columns look right, run the full folder and review its own estimate. Including the pilot PDF extracts it again and can incur a second extraction charge.

For an existing batch, `review report "BATCH"` shows status and `review export "BATCH"` rebuilds Excel offline. Use `review resume --review my_review "BATCH"` to continue with the saved settings. Start a new batch to apply edited rules. A call marked *uncertain* may already have been charged, so discuss that specific call before using `--resend-uncertain`. [Recovery details](README.md#read-and-recover-a-batch)
