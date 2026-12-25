from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

from research.private import RUN_ID_RE, ensure_private_layout

TRAINING_LOG_NAME = "TRAINING_LOG.md"
METHODS_NAME = "METHODS.md"
OUTCOMES = ("beat", "shortfall")
RETRAINS = ("weekly", "per_season")
SUMMARY_KEYS = {"model_id", "seasons", "method", "parameters", "retrain", "official",
                "outcomes"}
OUTCOME_KEYS = {"position", "stat", "outcome"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
TIMESTAMP_RE = re.compile(r"[0-9TZ:+.-]{1,40}\Z")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate(summary) -> dict:
    if not isinstance(summary, Mapping):
        raise ValueError("summary must be a mapping")
    keys = set(summary)
    if keys != SUMMARY_KEYS:
        missing = sorted(SUMMARY_KEYS - keys)
        unknown = sorted(map(str, keys - SUMMARY_KEYS))
        raise ValueError(f"summary keys wrong: missing {missing}, unknown {unknown}")
    model_id = summary["model_id"]
    if not isinstance(model_id, str) or not RUN_ID_RE.match(model_id):
        raise ValueError(f"bad model id: {model_id!r}")
    seasons = summary["seasons"]
    if (not isinstance(seasons, (tuple, list)) or len(seasons) != 2
            or not all(_is_int(s) for s in seasons)):
        raise ValueError("seasons must be (first, last) integers")
    if seasons[0] > seasons[1]:
        raise ValueError(f"season range runs backwards: {seasons[0]} > {seasons[1]}")
    method = summary["method"]
    if not isinstance(method, str) or not NAME_RE.match(method):
        raise ValueError(f"bad method name: {method!r}")
    parameters = summary["parameters"]
    if not isinstance(parameters, Mapping) or not all(isinstance(k, str) for k in parameters):
        raise ValueError("parameters must be a mapping with string keys")
    try:
        parameters_text = json.dumps(dict(parameters), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError(f"parameters must be plain JSON values: {error}") from None
    if summary["retrain"] not in RETRAINS:
        raise ValueError(f"retrain must be one of {RETRAINS}")
    if not isinstance(summary["official"], bool):
        raise ValueError("official must be a bool")
    outcomes = summary["outcomes"]
    if not isinstance(outcomes, (list, tuple)) or not outcomes:
        raise ValueError("outcomes must be a non-empty list")
    rows = {}
    for item in outcomes:
        if not isinstance(item, Mapping) or set(item) != OUTCOME_KEYS:
            raise ValueError(f"each outcome needs exactly {sorted(OUTCOME_KEYS)}")
        position, stat, outcome = item["position"], item["stat"], item["outcome"]
        for name in (position, stat):
            if not isinstance(name, str) or not NAME_RE.match(name):
                raise ValueError(f"bad position or stat name: {name!r}")
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}: {outcome!r}")
        if (position, stat) in rows:
            raise ValueError(f"duplicate outcome for {position} {stat}")
        rows[(position, stat)] = outcome
    return {
        "model_id": model_id,
        "range": f"{seasons[0]}-{seasons[1]}",
        "method": method,
        "parameters": parameters_text,
        "retrain": summary["retrain"],
        "official": "yes" if summary["official"] else "no",
        "rows": sorted(rows.items()),
    }


def _header(facts: dict) -> str:
    return f"## {facts['model_id']} {facts['range']}"


def _entry(facts: dict, timestamp: str | None = None) -> str:
    lines = [_header(facts), f"- method: {facts['method']}",
             f"- parameters: {facts['parameters']}", f"- retrain: {facts['retrain']}",
             f"- official: {facts['official']}"]
    if timestamp:
        lines.append(f"- recorded: {timestamp}")
    lines.extend(f"- {position} {stat}: {outcome}" for (position, stat), outcome in facts["rows"])
    return "\n".join(lines) + "\n\n"


def _read_existing(path: Path) -> str:
    if os.path.islink(path):
        raise ValueError(f"refusing a symlinked target: {path}")
    if not os.path.lexists(path):
        return ""
    if not path.is_file():
        raise ValueError(f"refusing a target that is not a file: {path}")
    return path.read_text(encoding="utf-8")


def _append(path: Path, text: str) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        raise ValueError(f"cannot append to {path}: {error}") from None
    with os.fdopen(fd, "ab") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text.encode("utf-8"))


def _add_once(path: Path, header: str, entry: str) -> None:
    if header in _read_existing(path).splitlines():
        return
    _append(path, entry)


def record(summary, private_dir, timestamp: str | None = None) -> tuple[Path, Path]:
    facts = _validate(summary)
    if timestamp is not None and (not isinstance(timestamp, str)
                                  or not TIMESTAMP_RE.match(timestamp)):
        raise ValueError(f"bad timestamp: {timestamp!r}")
    root = ensure_private_layout(private_dir)
    log_path = root / "notes" / TRAINING_LOG_NAME
    methods_path = root / "notes" / METHODS_NAME
    for path in (log_path, methods_path):
        _read_existing(path)
    _add_once(log_path, _header(facts), _entry(facts, timestamp))
    _add_once(methods_path, _header(facts), _entry(facts))
    return log_path, methods_path
