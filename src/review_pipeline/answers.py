"""Read one section's Responses answer field by field.

A malformed field is marked unreadable on its own; its readable siblings are kept.
A citation to a passage that was not sent is flagged on its field and the value is
kept. Nothing is coerced: a number sent as text is unreadable, not converted, and a
reported text value that is empty or only whitespace is unreadable (``blank_value``),
with the raw value kept under ``raw_value``. Values are kept exactly as received;
making them safe for a workbook cell is the delivery module's job.
"""
import math
import re

from .provider import strict_json

STATUSES = ("reported", "not_reported", "not_applicable")
MARKERS = {"not_reported": "N/R", "not_applicable": "N/A"}
YES = {"yes": True, "no": False}


def response_text(raw):
    """``(kind, text)`` from a Responses body: kind is ok, budget, refused or unreadable."""
    if not isinstance(raw, dict):
        return "unreadable", "the response was not a JSON object"
    status = raw.get("status")
    if status == "incomplete":
        reason = (raw.get("incomplete_details") or {}).get("reason")
        return ("budget", "the output limit was reached") if reason == "max_output_tokens" else (
            "unreadable", "the response is incomplete")
    if status != "completed":
        return "unreadable", "the response is not completed"
    chunks = []
    for item in raw.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") == "refusal":
                return "refused", "the model refused"
            if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                chunks.append(content["text"])
    if len(chunks) != 1:
        return "unreadable", "expected exactly one text output"
    return "ok", chunks[0]


def _words(text):
    return len(re.findall(r"\S+", text))


def read_field(spec, item, sent_ids):
    """One field's answer record: value, status, basis, anchors, note, flags and readable."""
    record = {"value": None, "status": None, "basis": "", "anchors": [], "note": "", "flags": [], "readable": False}
    if not isinstance(item, dict):
        record["flags"].append("missing" if item is None else "malformed")
        return record
    status = item.get("status")
    if status not in STATUSES:
        record["flags"].append("unknown_status")
        return record
    record["status"] = status
    for key in ("basis", "note"):
        value = item.get(key, "")
        if isinstance(value, str):
            record[key] = value
        elif value is not None:
            record["flags"].append("malformed_" + key)
    anchors = item.get("anchors", [])
    if isinstance(anchors, list) and all(isinstance(a, str) for a in anchors):
        record["anchors"] = list(anchors)
        bad = [a for a in anchors if a.lstrip("#") not in sent_ids]
        if bad:
            record["flags"].append("bad_citation")
            record["bad_anchors"] = bad
    else:
        record["flags"].append("malformed_anchors")
    value = item.get("value")
    if status != "reported":
        if value is not None:
            record["flags"].append("value_with_missing_marker")
        record["readable"] = True
        return record
    kind = spec.get("type", "text")
    if value is None:
        record["flags"].append("reported_without_value")
        return record
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            record["flags"].append("wrong_type")
            return record
    elif kind == "yes_no":
        if isinstance(value, str) and value.strip().lower() in YES:
            value = YES[value.strip().lower()]
        if not isinstance(value, bool):
            record["flags"].append("wrong_type")
            return record
    elif not isinstance(value, str):
        record["flags"].append("wrong_type")
        return record
    elif not value.strip():
        record["flags"].append("blank_value")
        record["raw_value"] = value
        return record
    record.update(value=value, readable=True)
    if kind == "text" and spec.get("max_words") and _words(value) > spec["max_words"]:
        record["flags"].append("over_word_limit")
    if not record["anchors"]:
        record["flags"].append("uncited")
    return record


def read_answer(raw, section, sent_ids):
    """The section's answer: ``state`` is complete, partial, unreadable, budget or refused."""
    sent_ids = {str(i) for i in sent_ids}
    kind, text = response_text(raw)
    result = {"state": kind, "reason": None if kind == "ok" else text, "fields": {}, "unexpected_fields": []}
    if kind != "ok":
        return result
    try:
        payload = strict_json(text)
    except ValueError:
        return {**result, "state": "unreadable", "reason": "the answer is not valid JSON"}
    fields = payload.get("fields") if isinstance(payload, dict) else None
    if not isinstance(fields, dict):
        return {**result, "state": "unreadable", "reason": "the answer has no fields object"}
    expected = [f["key"] for f in section["fields"]]
    result["unexpected_fields"] = sorted(set(fields) - set(expected))
    for spec in section["fields"]:
        result["fields"][spec["key"]] = read_field(spec, fields.get(spec["key"]), sent_ids)
    readable = sum(r["readable"] for r in result["fields"].values())
    result["state"] = ("complete" if readable == len(expected) else "partial" if readable else "unreadable")
    if result["state"] == "unreadable":
        result["reason"] = "no field could be read"
    return result


def cell_value(record):
    """What the workbook shows for one readable field record (None means blank)."""
    if record is None or not record.get("readable"):
        return None
    if record["status"] in MARKERS:
        return MARKERS[record["status"]]
    value = record["value"]
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, str) and not value.strip():
        return None
    return value
