"""The ``review`` command: run, resume, export, report and show-prompt.

``main(argv)`` returns an exit code: 0 done, 1 finished with failed, interrupted or
unrun work (or a declined confirmation), 2 a problem to fix before anything runs.
"""
import argparse
import json
import os
from pathlib import Path
import sys

from . import batch, delivery, provider


def _parser():
    parser = argparse.ArgumentParser(prog="review", description="Extract cited answers from research PDFs.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def where(sub):
        sub.add_argument("--runs", type=Path, default=None,
                         help="folder for batches and the shared cache (default: ./review-runs)")

    run = commands.add_parser("run", help="prepare a batch from a folder of PDFs, confirm the cost, run it")
    run.add_argument("--review", required=True, type=Path, help="your review folder")
    run.add_argument("--pdfs", required=True, type=Path, help="folder of PDFs to process")
    run.add_argument("--yes", action="store_true", help="skip the confirmation question")
    where(run)
    resume = commands.add_parser("resume", help="continue a saved batch with its saved review and settings")
    resume.add_argument("--review", type=Path, default=None,
                        help="your review folder: used to point out edits since the batch and to find a .env")
    resume.add_argument("batch", type=Path, metavar="BATCH")
    resume.add_argument("--yes", action="store_true", help="skip the confirmation question")
    resume.add_argument("--resend-uncertain", action="store_true",
                        help="also send again calls that were interrupted after sending (they may be charged twice)")
    where(resume)
    export = commands.add_parser("export", help="rebuild the workbook from a saved batch (no calls)")
    export.add_argument("batch", type=Path, metavar="BATCH")
    export.add_argument("--output", type=Path, default=None, help="workbook path (default: BATCH/results.xlsx)")
    report = commands.add_parser("report", help="status, cost, time and share of text sent (no calls)")
    report.add_argument("batch", type=Path, metavar="BATCH")
    report.add_argument("--json", action="store_true", help="print the report as JSON")
    show = commands.add_parser("show-prompt", help="print the exact extraction instructions for one section")
    show.add_argument("--review", required=True, type=Path, help="your review folder")
    show.add_argument("section", metavar="SECTION", help="the section's key (its file name without .toml)")
    return parser


def _load_review(path):
    """The review folder, or a BatchError carrying the loader's own file-and-setting message."""
    from . import config
    try:
        return config.load_review(path)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise batch.BatchError(str(exc) if not isinstance(exc, KeyError) else f"missing setting {exc}") from None


def _find_section(review, name):
    for section in review["sections"]:
        if section["key"] == name:
            return section
    raise batch.BatchError(f"No section {name!r} in this review. Sections: "
                           + ", ".join(s["key"] for s in review["sections"]))


def _money(value):
    return "unpriced" if value is None else f"${value:.4f}"


def _parts(parts):
    names = {"first": "the first attempt", "transport_retries": "up to {} safe retries",
             "low_effort_retry": "one low-effort retry if the output limit is hit", "repair": "one repeat of an unreadable answer"}
    return ", ".join(names[k].format(v) for k, v in parts.items() if v)


def _describe(plan, out):
    out(f"Batch: {plan['batch']}")
    out(f"Papers to process: {plan['papers']} ({plan['mode']} mode)")
    for item in plan["skipped"]:
        out(f"  Skipped {item['name']}: {item['reason']}")
    for item in plan.get("not_sendable", []):
        out(f"  Not sent, and not counted below: {item['name']}: {item['reason']}")
    for item in plan.get("terminal", []):
        out(f"  Not sent again (failed under these settings; needs a new run): {item['name']}: {item['reason']}")
    if plan["uncertain"]:
        out("Interrupted calls that may already have been charged (not sent again unless --resend-uncertain):")
        for name in plan["uncertain"]:
            out(f"  {name}")
    if not plan["services"]:
        return
    caps = plan["attempt_caps"]
    out("Paper text will be sent to:")
    for service in plan["services"]:
        model = f", model {service['model']}" if service.get("model") else ""
        out(f"  {service['service']} at {service['host']}{model}: {service['calls']} new call(s), "
            f"receives {service['receives']} (key from {service['key_env']})")
    if plan["jev_reused"]:
        out(f"  Jev scores reused from earlier runs: {plan['jev_reused']} (no calls)")
    out("Attempts that could be charged, at most (the runner enforces these caps):")
    for service in plan["services"]:
        kind = "jev" if service["service"].startswith("Jev") else "extraction"
        out(f"  {service['service']}: {service['max_attempts']} for {service['calls']} call(s) "
            f"({caps[kind]} per call: {_parts(caps[kind + '_parts'])})")
    estimate = plan["estimate"]
    if plan["extraction_calls"]:
        out(f"Extraction cost estimate (not a limit; {estimate['basis']}): "
            f"{_money(estimate['extraction_usd_estimate'])} if each call is sent once and uses its whole output "
            f"limit; {_money(estimate['extraction_usd_estimate_all_attempts'])} if every allowed attempt is used.")
        out(f"  Input: about {estimate['input_tokens_estimate']:,} tokens, estimated from text length "
            f"(~{estimate['chars_per_token']} characters per token; real tokenisers vary). Output: at most "
            f"{estimate['output_tokens_cap']:,} tokens if each call is sent once, "
            f"{estimate['output_tokens_cap_all_attempts']:,} with every attempt (max_output_tokens per attempt).")
        if plan["jev_calls"]:
            out("  Until Jev has chosen passages, each extraction request is sized as the whole paper, "
                "so this estimate is on the high side.")
        if estimate["images"]:
            out(f"  {estimate['images']} figure image(s) will be sent; image input is priced separately by the "
                "provider and is not in this estimate.")
        if estimate["extraction_usd_estimate"] is None:
            out("  Unpriced: the review sets no prices. A charge the provider reports is recorded when it sends one.")
    if plan["jev_calls"]:
        out(f"Jev cost estimate (not a limit): {_money(estimate.get('jev_usd_estimate'))} for one attempt each, "
            f"{_money(estimate.get('jev_usd_estimate_all_attempts'))} if every allowed attempt is used "
            f"({estimate['jev']}).")


def _confirm(assume_yes, ask, out):
    if assume_yes:
        return True
    try:
        answer = ask("Send these calls? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return True
    out("Nothing was sent.")
    return False


def _keys(plan, review, review_dir, environ):
    keys = {}
    if plan["extraction_calls"]:
        keys["extraction"] = provider.credential(review["provider"]["key_env"], review_dir=review_dir, environ=environ)
    if plan["jev_calls"]:
        keys["jev"] = provider.credential(provider.JEV_KEY_ENV, review_dir=review_dir, environ=environ)
    return keys


def _execute(batch_dir, plan, review, review_dir, args, *, transport, environ, ask, out, sleep, runs):
    if not plan["extraction_calls"] and not plan["jev_calls"]:
        if plan.get("not_sendable"):
            batch.mark_not_sendable(batch_dir, plan["not_sendable"])
        out("Nothing left to send.")
        path = delivery.write_workbook(batch_dir)
        out(f"Workbook: {path}")
        return 1 if plan["uncertain"] or plan.get("not_sendable") or plan.get("terminal") else 0
    keys = _keys(plan, review, review_dir, environ)      # before asking: a missing key stops here
    if not _confirm(args.yes, ask, out):
        return 1
    http = provider.Http(transport=transport)
    try:
        kwargs = {"sleep": sleep} if sleep else {}
        result = batch.execute(batch_dir, http=http, keys=keys, resend_uncertain=getattr(args, "resend_uncertain", False),
                               cache_dir=runs / "cache", out=out, **kwargs)
    finally:
        http.close()
    path = delivery.write_workbook(batch_dir)
    value = delivery.report(batch_dir)
    out(delivery.format_report(value))
    out(f"Workbook: {path}")
    out(f"Saved batch: {batch_dir}")
    unfinished = {k: n for k, n in value["sections"].items() if k != "answered"}
    if result["stop_cause"] and result.get("stop_remedy") == provider.NEW_RUN:
        out(f"The batch stopped: {result['stop_cause']}. A batch keeps the settings it was made with, so "
            "resuming it would fail the same way. Correct the setting named above in the review folder "
            "(provider.endpoint or provider.model) and start a new run with review run.")
    elif result["stop_cause"]:
        out(f"The batch stopped: {result['stop_cause']}. Fix it, then: review resume {batch_dir}")
    elif unfinished:
        out("Some sections have no answer; see the Run status sheet. `review resume` retries failed ones.")
    return 1 if unfinished or result["stop_cause"] else 0


def main(argv=None, *, transport=None, environ=None, ask=input, out=print, sleep=None, parse=None):
    """Run the command line. ``transport``, ``environ``, ``ask``, ``sleep`` and ``parse`` are test seams."""
    args = _parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    runs = Path(args.runs).resolve() if getattr(args, "runs", None) else batch.default_root()
    try:
        if args.command == "show-prompt":
            from . import prompts
            review = _load_review(args.review)
            out(prompts.instructions(review, _find_section(review, args.section)))
            return 0
        if args.command == "run":
            review = _load_review(args.review)
            batch_dir = batch.prepare(review, pdf_dir=args.pdfs, root=runs, review_dir=args.review,
                                      parse=parse, out=out)
            plan = batch.plan(batch_dir)
            _describe(plan, out)
            return _execute(batch_dir, plan, review, args.review, args, transport=transport, environ=environ,
                            ask=ask, out=out, sleep=sleep, runs=runs)
        if args.command == "resume":
            record = batch.load_batch(args.batch)
            review = record["review"]
            if args.review is not None:
                try:
                    changes = batch.review_changes(review, _load_review(args.review))
                except Exception as exc:
                    changes = [f"(the review folder could not be read: {exc})"]
                if changes:
                    out("The review folder has changed since this batch was made. Resume uses the batch's saved "
                        "review; start a new run to use the edits:")
                    for change in changes:
                        out(f"  {change}")
            with batch.batch_lock(args.batch):
                batch.recover(args.batch)
                batch.use_cached_scores(args.batch, batch.Cache(runs / "cache"))
            source = record.get("review_source")
            review_dir = args.review or (Path(source) if source and Path(source).is_dir() else None)
            plan = batch.plan(args.batch, resend_uncertain=args.resend_uncertain)
            _describe(plan, out)
            return _execute(Path(args.batch).resolve(), plan, review, review_dir, args, transport=transport,
                            environ=environ, ask=ask, out=out, sleep=sleep, runs=runs)
        if args.command == "export":
            path = delivery.write_workbook(args.batch, args.output)
            out(f"Workbook: {path}")
            return 0
        if args.command == "report":
            value = delivery.report(args.batch)
            out(json.dumps(value, indent=2) if args.json else delivery.format_report(value))
            return 0
    except (batch.BatchError, provider.CredentialMissing) as exc:
        out(f"error: {exc}")
        return 2
    except OSError as exc:
        where = f" {exc.filename}" if getattr(exc, "filename", None) else ""
        out(f"error: could not read or write{where} ({batch.os_reason(exc)})")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
