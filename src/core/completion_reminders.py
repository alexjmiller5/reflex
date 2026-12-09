"""Runtime-configured, prospective completion reminders with frozen delivery."""

import copy
import json
from datetime import date, timedelta

from core.season_reminders import _inventory
from core.soma_dispatch import _identity, _write_plan

STATE_KEY = "completion_reminders"


def _config(row, columns):
    config = row["config"]
    if isinstance(config, str):
        config = json.loads(config)
    for key in (
        "source_table",
        "title_column",
        "status_column",
        "finished_value",
        "title_template",
    ):
        if not isinstance(config[key], str) or not config[key].strip():
            raise ValueError(f"completion rule requires {key}")
    date_column = config.get("completion_date_column")
    if date_column is not None and (not isinstance(date_column, str) or not date_column.strip()):
        raise ValueError("completion_date_column must be a nonempty column name")
    config["title_template"].format(title="example")
    values = config["task_values"]
    protected = {
        "id",
        "created_at",
        "updated_at",
        "hub_at",
        "deleted_at",
        "title",
        "due",
        columns["title"],
        columns["due"],
    }
    if not isinstance(values, dict) or protected & values.keys():
        raise ValueError("task values cannot override identity, lifecycle, title or due date")
    return config


def _has_recent_completion(value, earliest, today):
    if not isinstance(value, str):
        return False
    try:
        completed_on = date.fromisoformat(value.split("T", 1)[0])
    except ValueError:
        return False
    return earliest <= completed_on <= today


def dispatch_completions(hub, state, rules_table, task_config, today):
    """Baseline each rule independently, then create at most one task per source ID."""
    if task_config is None:
        return ["completion reminders: staged until the Soma Tasks binding is selected"]
    columns = task_config["columns"]
    if columns["title"] == columns["due"]:
        raise ValueError("title and due date require distinct columns")
    rules = _inventory(hub, {"table": rules_table}, ["config"])
    configs = {
        key: _config(row, columns) for key, row in rules.items() if not row.get("deleted_at")
    }
    records = copy.deepcopy(state.get(STATE_KEY, {}))
    inventories = {}
    planned = 0
    for key, config in configs.items():
        binding = {
            k: config[k]
            for k in ("source_table", "title_column", "status_column", "finished_value")
        }
        if key in records and records[key]["binding"] != binding:
            raise ValueError("source rebinding requires a new completion rule ID")
        source_columns = [config["title_column"], config["status_column"]]
        date_column = config.get("completion_date_column")
        if date_column is not None:
            source_columns.append(date_column)
        source = _inventory(hub, {"table": config["source_table"]}, source_columns)
        baseline = key not in records
        record = records.setdefault(key, {"binding": binding, "plans": {}})
        if date_column is not None:
            previous_scan = record.get("observed_on")
            earliest = (
                date.fromisoformat(previous_scan) if previous_scan else today - timedelta(days=1)
            )
            record["observed_on"] = today.isoformat()
        else:
            record.pop("observed_on", None)
        for source_id, row in source.items():
            if (
                row.get("deleted_at")
                or row.get(config["status_column"]) != config["finished_value"]
                or source_id in record["plans"]
            ):
                continue
            if baseline:
                record["plans"][source_id] = {"items": [], "complete": True}
                continue
            if date_column is not None and not _has_recent_completion(
                row.get(date_column), earliest, today
            ):
                continue
            title = row.get(config["title_column"])
            if not isinstance(title, str) or not title.strip():
                raise ValueError("completed source requires a title before planning")
            task = {
                **config["task_values"],
                "id": _identity("completion", key, source_id),
                columns["title"]: config["title_template"].format(title=title),
                columns["due"]: today.isoformat(),
            }
            record["plans"][source_id] = {
                "items": [
                    {
                        "table": task_config["table"],
                        "row": task,
                        "adopted": False,
                        "delivered": False,
                    }
                ],
                "complete": False,
            }
            planned += 1
    # Read all targets before publishing intent, including pending plans for removed rules.
    targets = {task_config["table"]}
    targets.update(
        item["table"]
        for record in records.values()
        for plan in record["plans"].values()
        for item in plan["items"]
        if not plan["complete"]
    )
    for table in sorted(targets):
        inventories[table] = _inventory(hub, {"table": table}, [])
    if hub.dry_run:
        return [f"completion reminders: {planned} previewed"]
    state[STATE_KEY] = records
    for record in records.values():
        for plan in record["plans"].values():
            if not plan["complete"]:
                _write_plan(plan, hub, state, STATE_KEY, records, inventories)
    return [f"completion reminders: {planned} planned"]


def completion_control(hub, state, rules_table, task_config, today, action):
    """Inspect retained delivery or establish the first baseline, without a daily sweep."""
    if action not in {"baseline", "status"}:
        raise ValueError("completion action must be baseline or status")
    if action == "baseline":
        if hub.dry_run or not rules_table or task_config is None:
            raise ValueError(
                "baseline requires selected rules, task binding and non-dry-run client"
            )
        if STATE_KEY in state:
            raise ValueError("completion baseline already exists; use status")
        dispatch_completions(hub, state, rules_table, task_config, today)
    rules = []
    for key, record in sorted(state.get(STATE_KEY, {}).items()):
        plans = list(record["plans"].values())
        rules.append(
            {
                "id": key,
                "baseline_finished": sum(not p["items"] for p in plans),
                "planned_tasks": sum(len(p["items"]) for p in plans),
                "pending_tasks": sum(len(p["items"]) for p in plans if not p["complete"]),
            }
        )
    return {"action": action, "state_present": STATE_KEY in state, "rules": rules}
