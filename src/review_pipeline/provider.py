"""HTTP calls to the extraction endpoint and to Jev, credentials, and per-call cost.

Every call is one HTTPS POST. The outcome says whether the request certainly did
not reach the provider (``not_sent``: safe to send again), was answered, or may
have been received and charged without an answer reaching us (``uncertain``).
Only failures proven to happen before any byte left this machine (a header or
body that cannot be encoded, an unsupported URL, a refused connection or proxy)
count as not sent; a write cut short part-way, a lost answer or any unexpected
error after sending began stays uncertain. Provider error text is never kept:
only the HTTP status and a short error code.

HTTP statuses fall into three groups:

- batch-wide stops, where every call would get the same answer: rejected
  credentials and exhausted quota (fix outside the batch, then resume) and a
  missing endpoint or model (404/405: the batch's settings are frozen, so this
  needs a new run with corrected settings);
- section-only terminal failures: 413 means this one request is too large for
  the endpoint; the paper's other sections and the other papers carry on;
- safe retries: 408, 409, 429 and 5xx, a bounded number of times.
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import time

import httpx

JEV_KEY_ENV = "AI_GATEWAY_API_KEY"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
QUOTA_CODES = {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached",
               "quota_exceeded", "insufficient_funds"}
MODEL_CODES = {"model_not_found"}
RESUME, NEW_RUN = "resume", "new_run"
# Statuses that stop the whole batch: the same answer would come back for every paper.
# The remedy says whether resuming the frozen batch can help.
STOP_STATUSES = {401: ("credentials rejected", RESUME), 403: ("credentials rejected", RESUME),
                 404: ("endpoint or model not found", NEW_RUN), 405: ("endpoint not found", NEW_RUN)}
# Statuses that end one section only, with no retry under the same settings.
TERMINAL_STATUSES = {413: "the request is too large for this endpoint"}
RETRY_STATUSES = {408, 409, 429, 500, 502, 503, 504}
TIMEOUT = httpx.Timeout(connect=30.0, read=240.0, write=120.0, pool=120.0)
# Failures that happen before any request byte is written: nothing can have been charged.
NOT_SENT_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)
NOT_SENT_TERMINAL = (httpx.UnsupportedProtocol, httpx.InvalidURL, httpx.LocalProtocolError)


class CredentialMissing(ValueError):
    """A key variable named in the review is not set in the environment or a local .env."""


class CredentialInvalid(CredentialMissing):
    """A key value that cannot be sent in an HTTP header (the message never contains it)."""


def credential(name, *, review_dir=None, environ=None, cwd=None):
    """The value of key variable ``name``: the environment first, then ``.env`` in the review folder or here.

    The value is returned to the caller and never written anywhere by this package.
    """
    environ = os.environ if environ is None else environ
    value = environ.get(name)
    places = [f"environment variable {name}"]
    if not _usable(value):
        from dotenv import dotenv_values
        folders = [Path(review_dir)] if review_dir else []
        folders.append(Path(cwd) if cwd else Path.cwd())
        for folder in dict.fromkeys(p.resolve() for p in folders):
            path = folder / ".env"
            places.append(str(path))
            if path.is_file():
                try:
                    value = dotenv_values(path, interpolate=False).get(name)
                except Exception:
                    raise CredentialMissing(f"{path} could not be read; no calls were made") from None
                if _usable(value):
                    break
    if not _usable(value):
        raise CredentialMissing(f"No value for {name}. Set it in the environment or in a .env file "
                                f"({'; '.join(places[1:])}). No calls were made.")
    value = value.strip()
    problem = header_problem(value)
    if problem:
        # The value itself is never shown: it may be a real secret pasted with a typo.
        raise CredentialInvalid(f"The value of {name} {problem}, so it cannot be sent in an HTTP "
                                "Authorization header. Check the key; no calls were made.")
    return value


def header_problem(value):
    """Why ``value`` cannot follow ``Bearer `` in a header, or None. Never echoes the value."""
    if not isinstance(value, str) or not value:
        return "is empty"
    if any(ord(c) > 0x7E for c in value):
        return "contains non-ASCII characters"
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in value):
        return "contains spaces or control characters"
    return None


def _usable(value):
    return isinstance(value, str) and bool(value.strip()) and "\n" not in value.strip() and "${" not in value


@dataclass
class Outcome:
    """What one POST produced. ``kind`` is received, http_error, not_sent or uncertain.

    ``local`` qualifies ``not_sent``: ``retryable`` (connection or proxy refused) or
    ``terminal`` (the request cannot be formed or sent from here as configured).
    """
    kind: str
    http_status: int | None = None
    body: dict | None = None
    unreadable: bool = False
    error_type: str | None = None
    provider_code: str | None = None
    retry_after_s: float | None = None
    duration_s: float = 0.0
    local: str | None = None
    details: dict = field(default_factory=dict)

    def record(self):
        """The attempt fields worth keeping; never the provider's error message."""
        return {"outcome": self.kind, "http_status": self.http_status, "error_type": self.error_type,
                "provider_code": self.provider_code, "retry_after_s": self.retry_after_s,
                "local": self.local, "duration_s": round(self.duration_s, 3)}


def encode_body(body):
    """The exact bytes sent for ``body``; raises ValueError/TypeError when it cannot be encoded."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


class Http:
    """One shared ``httpx.Client``; ``transport`` lets tests answer without a network."""

    def __init__(self, transport=None, timeout=TIMEOUT):
        self._client = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False)

    def close(self):
        self._client.close()

    def post(self, url, body, key, *, clock=time.perf_counter):
        started = clock()
        # Preflight, before anything is handed to the network layer: a body or header that
        # cannot be encoded is a local, certain not-sent failure that a repeat cannot fix.
        try:
            data = encode_body(body)
        except (TypeError, ValueError):
            return Outcome("not_sent", error_type="RequestEncoding", local="terminal", duration_s=clock() - started)
        if header_problem(key):
            return Outcome("not_sent", error_type="InvalidHeaderValue", local="terminal",
                           duration_s=clock() - started)
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        try:
            response = self._client.post(url, content=data, headers=headers)
            raw = response.content[:MAX_RESPONSE_BYTES + 1]
        except NOT_SENT_RETRYABLE as exc:
            # The connection (or the proxy tunnel) was never established: nothing was sent.
            return Outcome("not_sent", error_type=type(exc).__name__, local="retryable",
                           duration_s=clock() - started)
        except NOT_SENT_TERMINAL as exc:
            # Rejected by the local HTTP layer before writing: nothing was sent, and the
            # same request would be rejected again.
            return Outcome("not_sent", error_type=type(exc).__name__, local="terminal",
                           duration_s=clock() - started)
        except Exception as exc:  # noqa: BLE001 - anything else may have happened after sending began
            # A write cut short, a lost answer or an unexpected fault: the provider may have
            # received the request and billed it, so it is never treated as safe to repeat.
            return Outcome("uncertain", error_type=type(exc).__name__, duration_s=clock() - started)
        duration = clock() - started
        body, unreadable = None, False
        if len(raw) > MAX_RESPONSE_BYTES:
            unreadable = True
        else:
            try:
                body = strict_json(raw.decode("utf-8"))
                unreadable = not isinstance(body, dict)
                body = body if isinstance(body, dict) else None
            except (UnicodeDecodeError, ValueError, RecursionError):
                unreadable = True
        if response.status_code == 200:
            return Outcome("received", http_status=200, body=body, unreadable=unreadable, duration_s=duration)
        return Outcome("http_error", http_status=response.status_code, provider_code=_error_code(body),
                       retry_after_s=_retry_after(response.headers.get("retry-after")),
                       error_type="HTTPStatus", duration_s=duration)


def _error_code(body):
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        for key in ("code", "type"):
            value = error.get(key)
            if isinstance(value, str) and len(value) <= 64 and value.replace("_", "").replace("-", "").isalnum():
                return value
    return None


def _retry_after(value):
    try:
        delay = float(value)
    except (TypeError, ValueError):
        return None
    return delay if math.isfinite(delay) and delay >= 0 else None


def strict_json(text):
    """Parse JSON, refusing duplicate keys and non-finite numbers."""
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("Duplicate JSON key: " + key)
            value[key] = item
        return value

    def invalid(value):
        raise ValueError("Non-finite JSON number: " + value)
    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)


def stop_cause(outcome):
    """``(cause, remedy)`` when this outcome stops the whole batch, else None.

    ``remedy`` is ``resume`` (fix the key or the account, then resume the batch) or
    ``new_run`` (the frozen settings are wrong: correct the review, start a new run).
    """
    if outcome.kind == "not_sent" and outcome.local == "terminal":
        if outcome.error_type == "InvalidHeaderValue":
            return "the key value cannot be sent in an HTTP header", RESUME
        if outcome.error_type in ("UnsupportedProtocol", "InvalidURL"):
            return "the endpoint address cannot be used", NEW_RUN
        return None
    if outcome.kind != "http_error":
        return None
    if outcome.provider_code in QUOTA_CODES:
        return "quota exhausted", RESUME
    if outcome.provider_code in MODEL_CODES:
        return "model not found", NEW_RUN
    return STOP_STATUSES.get(outcome.http_status)


def terminal_cause(outcome):
    """Why this call can never succeed under the same settings (section only), or None."""
    if outcome.kind == "http_error":
        return TERMINAL_STATUSES.get(outcome.http_status)
    if outcome.kind == "not_sent" and outcome.local == "terminal":
        return f"the request could not be formed on this machine ({outcome.error_type})"
    return None


def retryable(outcome):
    """A failure that certainly cost nothing and may clear up, so sending again is safe."""
    if outcome.kind == "not_sent":
        return outcome.local != "terminal"
    return (outcome.kind == "http_error" and outcome.http_status in RETRY_STATUSES
            and outcome.provider_code not in QUOTA_CODES)


def _rate(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("Invalid price")
    return number


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Invalid token count")
    return value


def call_cost(raw, prices=None):
    """The cost of one answered call: the provider's own figure, else configured prices, else unpriced.

    ``prices`` is ``{"input_per_million", "output_per_million"}`` or None. Responses usage uses
    ``input_tokens``/``output_tokens``; the Gateway's Jev usage uses ``inputTokens``/``outputTokens``.
    """
    raw = raw if isinstance(raw, dict) else {}
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    tokens = {"input": usage.get("input_tokens", usage.get("inputTokens")),
              "output": usage.get("output_tokens", usage.get("outputTokens"))}
    tokens = {k: v if type(v) is int and v >= 0 else None for k, v in tokens.items()}
    metadata = raw.get("providerMetadata") or raw.get("provider_metadata") or {}
    gateway = metadata.get("gateway") if isinstance(metadata, dict) else None
    if isinstance(gateway, dict) and gateway.get("cost") is not None:
        try:
            return {"usd": float(_rate(gateway["cost"])), "basis": "provider_reported", "tokens": tokens}
        except (InvalidOperation, TypeError, ValueError):
            pass
    if prices and prices.get("input_per_million") is not None and prices.get("output_per_million") is not None:
        try:
            amount = (Decimal(_count(tokens["input"])) * _rate(prices["input_per_million"])
                      + Decimal(_count(tokens["output"])) * _rate(prices["output_per_million"])) / 1_000_000
            return {"usd": float(amount), "basis": prices.get("basis", "configured_prices"), "tokens": tokens}
        except (InvalidOperation, TypeError, ValueError):
            pass
    return {"usd": None, "basis": "unpriced", "tokens": tokens}


def summarize_costs(costs):
    """Add call costs; unpriced calls are counted, never treated as free."""
    known = sum((Decimal(str(c["usd"])) for c in costs if c and c.get("usd") is not None), Decimal(0))
    unpriced = sum(1 for c in costs if not c or c.get("usd") is None)
    bases = sorted({c["basis"] for c in costs if c and c.get("usd") is not None})
    return {"known_usd": float(known), "unpriced_calls": unpriced, "priced_calls": len(costs) - unpriced,
            "bases": bases, "complete": unpriced == 0}
