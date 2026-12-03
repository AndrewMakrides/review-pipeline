# Meditation review example

The review our meditation study ran, rewritten as a review folder for this engine: 15 sections and 70 extracted fields. It is a worked example, not a record of the study. The prompts that produced the study's results are in the [published meditation pipeline](https://github.com/AndrewMakrides/SR-AI-Pipeline/tree/public-release-2026-12-03). This example was built from its commit 89181a6, which has the same prompts.

Where the study's rules describe things only its own code did (number conversions, mean differences, comparator slot records, the inclusion check), the wording here is changed so the files say only what this engine does. [DIFFERENCES.md](DIFFERENCES.md) lists every change with its reason. Field rules not listed there are word for word the study's rules, and every Jev description is the one Jev ran with.

Copy the folder and supply your own PDFs. The example uses the same Vercel key (`AI_GATEWAY_API_KEY`) for Jev and Qwen extraction. To send extraction to a different host, edit `[provider]` in your copy of `review.toml`, including its key variable and prices. Jev still uses the Vercel key in `mode = "jev"`. [Extraction host examples](../../README.md#choose-an-extraction-host)

```sh
cp -R examples/meditation_review my_meditation_review
review show-prompt --review my_meditation_review psychological_measures
```

`provenance/` holds the offline copy of what the release sent and the script that rebuilt this folder from it. Neither is needed to run the review.
