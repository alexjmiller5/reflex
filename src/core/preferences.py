"""Validate and select one Reflex preference snapshot before running automation."""

import json
import re
from datetime import date
from string import Formatter
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from core.config import Settings

_TASK_COLUMNS = {
    "title",
    "status",
    "due",
    "completed",
    "tags",
    "priority",
    "notes",
    "links",
    "blocked_by",
}
_GIFT_COLUMNS = {"description", "recipient_ids", "gift_on", "occasion"}
_EPISODE_COLUMNS = {
    "show_column",
    "season_column",
    "number_column",
    "air_date_column",
    "status_column",
}
_RESERVED = {"id", "created_at", "updated_at", "hub_at", "deleted_at"}


def _require(condition):
    if not condition:
        raise ValueError("invalid Reflex preferences")


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", value) is not None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _mapping(binding, required):
    columns = binding["columns"]
    _require(
        _identifier(binding["table"]) and isinstance(columns, dict) and required <= columns.keys()
    )
    _require(all(_identifier(column) for column in columns.values()))
    names = {value.lower() for value in columns.values()}
    _require(len(names) == len(columns) and not names & _RESERVED)
    return columns


def _template(template, **example):
    _require(_text(template))
    for _, field, spec, conversion in Formatter().parse(template):
        if field is not None:
            _require(field in example and not spec and conversion is None)
    return template.format(**example)


def _tasks(binding):
    columns = _mapping(binding, _TASK_COLUMNS)
    ZoneInfo(binding["time_zone"])
    start = binding.get("day_start_minutes", 0)
    _require(type(start) is int and 0 <= start <= 1439)
    if "completion_history" in binding:
        values = binding["completion_history"]
        _require(isinstance(values, list) and values and all(map(_text, values)))
    if "retired_dates" in binding:
        retired = binding["retired_dates"]
        _require(isinstance(retired, dict))
        for table, dates in retired.items():
            _require(
                _identifier(table) and isinstance(dates, list) and all(map(_identifier, dates))
            )
        if columns["completed"] in retired.get(binding["table"], []):
            _require(bool(binding.get("completion_history")))
    defaults = binding.get("defaults", {})
    _require(isinstance(defaults, dict) and defaults.keys() <= columns.keys())
    adoptions = binding.get("adoptions", [])
    _require(isinstance(adoptions, list))
    for item in adoptions:
        _require(all(_text(item[key]) for key in ("spec_key", "template_key", "target_id")))
        date.fromisoformat(item["occurrence"])
    if "keepalive_defaults" in binding:
        keepalive = binding["keepalive_defaults"]
        _require(isinstance(keepalive["tags"], list) and all(map(_text, keepalive["tags"])))
        _require(_text(keepalive["priority"]))
        if keepalive.get("lane"):
            _require(_text(keepalive["lane"]) and "lane" in columns)
    if "gifts" in binding:
        gifts = binding["gifts"]
        gift_columns = _mapping(gifts, _GIFT_COLUMNS)
        defaults = gifts["defaults"]
        _require(isinstance(defaults, dict) and defaults.keys() <= gift_columns.keys())
        _require(_text(defaults["occasion"]))
        date.fromisoformat(_template(gifts["date_template"], year=2030))
        _template(gifts["description_template"], name="Example", year=2030)


def _season(binding, task_binding):
    shows, episodes = binding["shows"], binding["episodes"]
    _require(all(_identifier(shows[key]) for key in ("table", "title_column")))
    _require(all(_identifier(episodes[key]) for key in _EPISODE_COLUMNS | {"table"}))
    _require(_text(episodes["finished_value"]))
    prefixes = binding["title_prefixes"]
    _require(isinstance(prefixes, list) and prefixes and all(map(_text, prefixes)))
    _template(binding["title_template"], title="Example", season=1)
    values = binding.get("task_values", {})
    columns = task_binding["columns"]
    reserved = _RESERVED | {"title", "due", columns["title"].lower(), columns["due"].lower()}
    _require(isinstance(values, dict) and all(_identifier(key) for key in values))
    _require(not reserved.intersection(key.lower() for key in values))


def _read_preferences(hub):
    try:
        rows = hub.workflow_preferences()
        kinds = {"task-binding": "Task Binding", "season-reminders": "Season Reminders"}
        payloads = {}
        for row in rows:
            row_id = row["id"]
            _require(row_id not in payloads and row["kind"] == kinds[row_id])
            _require(row["deleted_at"] is None)
            raw = row["config"]
            payload = json.loads(raw) if isinstance(raw, str) else raw
            _require(isinstance(payload, dict) and type(payload["v"]) is int and payload["v"] == 1)
            payloads[row_id] = payload
        _require(payloads.keys() == kinds.keys())
        task_payload, season_payload = payloads["task-binding"], payloads["season-reminders"]
        _require(task_payload.keys() == {"v", "binding"})
        tasks = task_payload["binding"]
        _tasks(tasks)
        enabled = season_payload["enabled"]
        _require(type(enabled) is bool)
        expected = {"v", "enabled", "binding"} if enabled else {"v", "enabled"}
        _require(season_payload.keys() == expected)
        season = season_payload["binding"] if enabled else None
        if enabled:
            _season(season, tasks)
        return tasks, season
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, ZoneInfoNotFoundError):
        raise ValueError("invalid Reflex preferences") from None
    except httpx.HTTPError:
        raise ValueError("could not read Reflex preferences") from None


def compare_preferences(settings: Settings, hub) -> dict[str, bool]:
    tasks, season = _read_preferences(hub)

    def equal(candidate, configured):
        return json.dumps(candidate, sort_keys=True) == json.dumps(configured, sort_keys=True)

    return {
        "task_binding_matches": equal(tasks, settings.soma_tasks_config),
        "season_reminders_match": equal(season, settings.soma_season_reminders_config),
    }


def resolve_preferences(settings: Settings, hub) -> Settings:
    if settings.soma_preferences_source == "env":
        return settings
    _require(settings.soma_preferences_source == "soma")
    tasks, season = _read_preferences(hub)
    resolved = settings.model_copy(
        update={
            "soma_tasks_config": tasks,
            "soma_season_reminders_config": season,
        }
    )
    return resolved
