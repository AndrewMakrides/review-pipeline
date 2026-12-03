"""Read and check a researcher's review folder.

A review folder holds ``review.toml`` (topic, section order, provider, routing,
workers), ``shared_rules.md`` (rules every section follows) and one
``sections/<key>.toml`` per section. ``load_review`` returns one JSON-safe dict
that the prompt renderer, the response schema, the runner and the workbook all
read, so the files are the only place a review is defined.

Every problem is reported before any call is made, each on its own line as
``file: setting: problem``. Unknown settings are errors, not ignored, so a
misspelled name never silently falls back to a default.
"""
from difflib import get_close_matches
import math
from pathlib import Path
import re
import tomllib

REVIEW_FILE = "review.toml"
SHARED_RULES_FILE = "shared_rules.md"
SECTIONS_DIR = "sections"

FIELD_TYPES = ("text", "number", "yes_no")
ROUTING_MODES = ("jev", "whole")
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")

DEFAULT_WORKERS = 4
DEFAULT_MAX_OUTPUT_TOKENS = 16000
DEFAULT_ROUTING = {
    "mode": "jev",
    "threshold": 0.40,
    "first_page": [],
    "figures": [],
    "fallback_threshold": 0.20,
    "minimum_bytes": 1500,
}

_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_REVIEW_KEYS = ("topic", "sections", "workers", "provider", "routing")
_PROVIDER_KEYS = ("endpoint", "model", "key_env", "reasoning_effort", "max_output_tokens",
                  "input_per_million", "output_per_million")
_ROUTING_KEYS = tuple(DEFAULT_ROUTING)
_SECTION_KEYS = ("title", "about", "rules", "threshold", "fields")
_FIELD_KEYS = ("key", "heading", "type", "about", "rule", "when_missing", "max_words", "example")


class ReviewError(ValueError):
    """The review folder cannot be used; ``problems`` lists each ``file: setting: problem``."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("The review cannot be used; no calls were made.\n"
                         + "\n".join("  " + p for p in self.problems))


class _Problems:
    def __init__(self):
        self.items = []

    def add(self, path, setting, problem):
        where = f"{path}: {setting}" if setting else f"{path}"
        self.items.append(f"{where}: {problem}")


def _suggest(name, allowed):
    close = get_close_matches(name, allowed, n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""


def _unknown(problems, path, prefix, table, allowed):
    for name in table:
        if name not in allowed:
            problems.add(path, prefix + name, "unknown setting" + _suggest(name, allowed)
                         + "; allowed: " + ", ".join(allowed))


def _read_toml(path, problems):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.add(path, "", "file not found")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        problems.add(path, "", f"cannot be read ({exc.__class__.__name__})")
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        problems.add(path, "", f"not valid TOML: {exc}")
        return None


def _text(problems, path, setting, value, *, required=True, default=""):
    if value is None:
        if required:
            problems.add(path, setting, "missing; write it as text")
        return default
    if not isinstance(value, str):
        problems.add(path, setting, f"must be text, not {_kind(value)}")
        return default
    if required and not value.strip():
        problems.add(path, setting, "must not be empty")
    return value.strip()


def _kind(value):
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a table"
    return type(value).__name__


def _integer(problems, path, setting, value, *, default, minimum):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        problems.add(path, setting, f"must be a whole number, not {_kind(value)}")
        return default
    if value < minimum:
        problems.add(path, setting, f"must be at least {minimum}")
        return default
    return value


def _fraction(problems, path, setting, value, *, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        problems.add(path, setting, f"must be a number between 0 and 1, not {_kind(value)}")
        return default
    if not 0 <= value <= 1:
        problems.add(path, setting, "must be between 0 and 1")
        return default
    return float(value)


def _price(problems, path, setting, value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        problems.add(path, setting, "must be a number of US dollars per million tokens, 0 or more")
        return None
    return float(value)


def _provider(table, path, problems):
    setting = "[provider]"
    if table is None:
        problems.add(path, setting, "missing; give endpoint, model and key_env")
        table = {}
    elif not isinstance(table, dict):
        problems.add(path, setting, "must be a table")
        table = {}
    _unknown(problems, path, "provider.", table, _PROVIDER_KEYS)
    endpoint = _text(problems, path, "provider.endpoint", table.get("endpoint"))
    if endpoint and not re.match(r"^https?://[^\s/]+", endpoint):
        problems.add(path, "provider.endpoint",
                     "must be the full https:// address requests are posted to (for example .../v1/responses)")
    model = _text(problems, path, "provider.model", table.get("model"))
    key_env = _text(problems, path, "provider.key_env", table.get("key_env"))
    if key_env and not _ENV_NAME.match(key_env):
        problems.add(path, "provider.key_env",
                     "must be the NAME of an environment variable (letters, digits, _), never the key itself")
    effort = table.get("reasoning_effort")
    if effort is not None:
        effort = _text(problems, path, "provider.reasoning_effort", effort)
        if effort and effort not in REASONING_EFFORTS:
            problems.add(path, "provider.reasoning_effort",
                         "must be one of " + ", ".join(REASONING_EFFORTS) + _suggest(effort, REASONING_EFFORTS))
            effort = None
        effort = effort or None
    prices = {key: _price(problems, path, "provider." + key, table.get(key))
              for key in ("input_per_million", "output_per_million")}
    if (table.get("input_per_million") is None) != (table.get("output_per_million") is None):
        problems.add(path, "provider.input_per_million",
                     "give both input_per_million and output_per_million, or neither (the run is then unpriced "
                     "unless the provider reports a charge)")
    return {
        "endpoint": endpoint,
        "model": model,
        "key_env": key_env,
        "reasoning_effort": effort,
        "max_output_tokens": _integer(problems, path, "provider.max_output_tokens", table.get("max_output_tokens"),
                                      default=DEFAULT_MAX_OUTPUT_TOKENS, minimum=1),
        **prices,
    }


def _pins(problems, path, setting, value, sections):
    """``true`` (every section), ``false`` or a list of section keys; always returned as a list."""
    if value is None:
        return []
    if isinstance(value, bool):
        return list(sections) if value else []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        problems.add(path, setting, "must be true, false or a list of section names")
        return []
    pins = []
    for name in value:
        if name not in sections:
            problems.add(path, setting, f"'{name}' is not a section in 'sections'" + _suggest(name, sections))
        elif name not in pins:
            pins.append(name)
    return pins


def _routing(table, path, problems, sections):
    if table is None:
        table = {}
    elif not isinstance(table, dict):
        problems.add(path, "[routing]", "must be a table")
        table = {}
    _unknown(problems, path, "routing.", table, _ROUTING_KEYS)
    mode = table.get("mode", DEFAULT_ROUTING["mode"])
    if mode not in ROUTING_MODES:
        problems.add(path, "routing.mode", "must be \"jev\" or \"whole\""
                     + (_suggest(mode, ROUTING_MODES) if isinstance(mode, str) else ""))
        mode = DEFAULT_ROUTING["mode"]
    return {
        "mode": mode,
        "threshold": _fraction(problems, path, "routing.threshold", table.get("threshold"),
                               default=DEFAULT_ROUTING["threshold"]),
        "first_page": _pins(problems, path, "routing.first_page", table.get("first_page"), sections),
        "figures": _pins(problems, path, "routing.figures", table.get("figures"), sections),
        "fallback_threshold": _fraction(problems, path, "routing.fallback_threshold",
                                        table.get("fallback_threshold"),
                                        default=DEFAULT_ROUTING["fallback_threshold"]),
        "minimum_bytes": _integer(problems, path, "routing.minimum_bytes", table.get("minimum_bytes"),
                                  default=DEFAULT_ROUTING["minimum_bytes"], minimum=0),
    }


def _example(problems, path, setting, value, kind):
    if value is None:
        return None
    ok = {"text": isinstance(value, str) and bool(value.strip()),
          "number": isinstance(value, (int, float)) and not isinstance(value, bool)
          and math.isfinite(value),
          "yes_no": isinstance(value, bool)}[kind]
    if not ok:
        want = {"text": "text", "number": "a number", "yes_no": "true or false"}[kind]
        problems.add(path, setting, f"a {kind} field's example must be {want}, not {_kind(value)}")
        return None
    return value


def _field(item, index, path, problems, seen):
    where = f"fields[{index}]"
    if not isinstance(item, dict):
        problems.add(path, where, "must be a [[fields]] table")
        return None
    key = item.get("key")
    if isinstance(key, str) and key:
        where = f"fields[{index}] ({key})"
    _unknown(problems, path, where + ".", item, _FIELD_KEYS)
    key = _text(problems, path, where + ".key", item.get("key"))
    if key and not _KEY.match(key):
        problems.add(path, where + ".key",
                     "must start with a lowercase letter and use only lowercase letters, digits and _")
    elif key in seen:
        problems.add(path, where + ".key", f"duplicate field key '{key}' in this section")
    seen.add(key)
    kind = item.get("type")
    if kind not in FIELD_TYPES:
        problems.add(path, where + ".type", "must be \"text\", \"number\" or \"yes_no\""
                     + (_suggest(kind, FIELD_TYPES) if isinstance(kind, str) else ""))
        kind = "text"
    max_words = item.get("max_words")
    if max_words is not None:
        if kind != "text":
            problems.add(path, where + ".max_words", "applies only to text fields")
            max_words = None
        else:
            max_words = _integer(problems, path, where + ".max_words", max_words, default=None, minimum=1)
    return {
        "key": key,
        "heading": _text(problems, path, where + ".heading", item.get("heading")),
        "type": kind,
        "about": _text(problems, path, where + ".about", item.get("about")),
        "rule": _text(problems, path, where + ".rule", item.get("rule")),
        "when_missing": _text(problems, path, where + ".when_missing", item.get("when_missing"), required=False),
        "max_words": max_words,
        "example": _example(problems, path, where + ".example", item.get("example"), kind),
    }


def load_section(path, problems=None):
    """One section file as a dict; its key is the file name without ``.toml``."""
    own = problems is None
    problems = problems or _Problems()
    path = Path(path)
    key = path.stem
    data = _read_toml(path, problems)
    section = None
    if data is not None:
        if not _KEY.match(key):
            problems.add(path, "", "the file name must start with a lowercase letter and use only lowercase "
                                   "letters, digits and _ (it becomes the section name)")
        _unknown(problems, path, "", data, _SECTION_KEYS)
        threshold = data.get("threshold")
        if threshold is not None:
            threshold = _fraction(problems, path, "threshold", threshold, default=None)
        fields_table = data.get("fields")
        fields, seen = [], set()
        if fields_table is None:
            problems.add(path, "fields", "missing; add at least one [[fields]] entry")
        elif not isinstance(fields_table, list) or not fields_table:
            problems.add(path, "fields", "must be one or more [[fields]] entries")
        else:
            fields = [f for i, item in enumerate(fields_table)
                      if (f := _field(item, i, path, problems, seen)) is not None]
        section = {
            "key": key,
            "title": _text(problems, path, "title", data.get("title")),
            "rules": _text(problems, path, "rules", data.get("rules"), required=False),
            "about": _text(problems, path, "about", data.get("about"), required=False),
            "threshold": threshold,
            "fields": fields,
        }
    if own and problems.items:
        raise ReviewError(problems.items)
    return section


def load_review(path):
    """The whole review as a JSON-safe dict, or ``ReviewError`` naming every problem.

    ``path`` is the review folder (or its ``review.toml``).
    """
    root = Path(path)
    if root.name == REVIEW_FILE and root.is_file():
        root = root.parent
    problems = _Problems()
    if not root.is_dir():
        raise ReviewError([f"{root}: review folder not found"])
    review_path = root / REVIEW_FILE
    data = _read_toml(review_path, problems) or {}
    _unknown(problems, review_path, "", data, _REVIEW_KEYS)
    topic = _text(problems, review_path, "topic", data.get("topic"))

    order = data.get("sections")
    if order is None:
        problems.add(review_path, "sections", "missing; list the section names in the order they run")
        order = []
    elif not isinstance(order, list) or not all(isinstance(s, str) for s in order) or not order:
        problems.add(review_path, "sections", "must be a non-empty list of section names")
        order = []
    names = []
    for name in order:
        if name in names:
            problems.add(review_path, "sections", f"'{name}' is listed twice")
        else:
            names.append(name)

    sections_dir = root / SECTIONS_DIR
    files = {p.stem: p for p in sorted(sections_dir.glob("*.toml"))} if sections_dir.is_dir() else {}
    if not sections_dir.is_dir():
        problems.add(sections_dir, "", "folder not found; put one <name>.toml per section here")
    for name in names:
        if name not in files:
            problems.add(review_path, "sections",
                         f"'{name}' has no file {SECTIONS_DIR}/{name}.toml" + _suggest(name, list(files)))
    for name in files:
        if name not in names:
            problems.add(files[name], "", f"this section is not listed in {REVIEW_FILE} 'sections'; "
                                          "add it there or remove the file")

    sections = []
    for name in names:
        if name in files:
            section = load_section(files[name], problems)
            if section is not None:
                sections.append(section)

    shared_path = root / SHARED_RULES_FILE
    shared_rules = ""
    try:
        shared_rules = shared_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        problems.add(shared_path, "", "file not found; create it (it may be empty)")
    except (OSError, UnicodeDecodeError) as exc:
        problems.add(shared_path, "", f"cannot be read ({exc.__class__.__name__})")

    workers = _integer(problems, review_path, "workers", data.get("workers"), default=DEFAULT_WORKERS, minimum=1)
    provider = _provider(data.get("provider"), review_path, problems)
    routing = _routing(data.get("routing"), review_path, problems, names)
    for section in sections:
        threshold = routing["threshold"] if section["threshold"] is None else section["threshold"]
        if routing["fallback_threshold"] > threshold:
            problems.add(files[section["key"]] if section["threshold"] is not None else review_path,
                         "threshold" if section["threshold"] is not None else "routing.fallback_threshold",
                         f"fallback_threshold ({routing['fallback_threshold']}) is above the threshold for "
                         f"'{section['key']}' ({threshold}); the fallback must be the lower bar")

    if problems.items:
        raise ReviewError(problems.items)
    return {
        "topic": topic,
        "shared_rules": shared_rules,
        "sections": sections,
        "provider": provider,
        "routing": routing,
        "workers": workers,
    }


def section_by_key(review, key):
    """The section named ``key`` (its file name), or a ``ReviewError`` listing the names."""
    for section in review["sections"]:
        if section["key"] == key:
            return section
    names = [s["key"] for s in review["sections"]]
    raise ReviewError([f"section '{key}' is not in this review" + _suggest(key, names)
                       + "; sections: " + ", ".join(names)])
