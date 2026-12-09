"""User-level completions create one optional follow-up, with retained delivery."""

import copy
import json
from datetime import date

import pytest

from core.completion_reminders import dispatch_completions

TODAY = date(2030, 1, 2)
TASKS = {"table": "work_items", "columns": {"title": "name", "due": "due_on"}}
CONFIG = {
    "source_table": "media",
    "title_column": "label",
    "status_column": "state",
    "finished_value": "Finished",
    "title_template": "Explore music from {title}, if interested",
    "task_values": {
        "status": "To Do",
        "priority": "High",
        "lane": "Me",
        "notes": "Listen if interested; skipping is fine.",
    },
}


class Hub:
    dry_run = False
    fail = False

    def __init__(self):
        self.tables = {
            "rules": [{"id": "rule-a", "config": json.dumps(CONFIG)}],
            "media": [],
            "work_items": [],
        }

    def pull_rows(self, table, columns):
        return [
            {k: copy.deepcopy(v) for k, v in r.items() if k in columns} for r in self.tables[table]
        ]

    def insert_rows(self, table, rows):
        existing = {r["id"] for r in self.tables[table]}
        self.tables[table].extend(copy.deepcopy(r) for r in rows if r["id"] not in existing)
        if self.fail:
            raise TimeoutError("committed, acknowledgment lost")
        return {
            "inserted": [r["id"] for r in rows if r["id"] not in existing],
            "existing": [r["id"] for r in rows if r["id"] in existing],
            "rejected": [],
        }


def run(hub, state):
    return dispatch_completions(hub, state, "rules", TASKS, TODAY)


def test_first_scan_skips_old_completions_then_new_completion_creates_optional_task_once():
    hub, state = Hub(), {}
    hub.tables["media"] = [
        {"id": "old", "label": "Old Film", "state": "Finished"},
        {"id": "new", "label": "New Film", "state": "In Progress"},
    ]
    run(hub, state)
    assert hub.tables["work_items"] == []
    hub.tables["media"][1]["state"] = "Finished"
    run(hub, state)
    row = hub.tables["work_items"][0]
    assert row["name"] == "Explore music from New Film, if interested"
    assert row["due_on"] == "2030-01-02"
    assert row["lane"] == "Me" and row["status"] == "To Do" and row["priority"] == "High"
    assert row["notes"] == "Listen if interested; skipping is fine."
    hub.tables["media"][1].update(label="Renamed Film", state="In Progress")
    run(hub, state)
    hub.tables["media"][1]["state"] = "Finished"
    run(hub, state)
    assert hub.tables["work_items"] == [row]


def test_rule_added_later_gets_its_own_baseline():
    hub, state = Hub(), {}
    run(hub, state)
    hub.tables["media"] = [{"id": "old", "label": "Old Film", "state": "Finished"}]
    hub.tables["rules"].append({"id": "rule-b", "config": CONFIG})
    run(hub, state)
    assert len(hub.tables["work_items"]) == 1
    run(hub, state)
    assert len(hub.tables["work_items"]) == 1


def test_lost_ack_preserves_frozen_body_and_user_deleted_target():
    hub, state = Hub(), {}
    run(hub, state)
    hub.tables["media"] = [{"id": "a", "label": "Example", "state": "Finished"}]
    hub.fail = True
    with pytest.raises(TimeoutError):
        run(hub, state)
    row = copy.deepcopy(hub.tables["work_items"][0])
    hub.tables["work_items"][0].update(status="Completed", deleted_at="2030-01-03T00:00:00.000Z")
    hub.fail = False
    hub.tables["rules"][0]["config"] = {**CONFIG, "title_template": "Changed {title}"}
    run(hub, state)
    assert len(hub.tables["work_items"]) == 1
    assert hub.tables["work_items"][0]["name"] == row["name"]
    assert hub.tables["work_items"][0]["status"] == "Completed"
    assert hub.tables["work_items"][0]["deleted_at"]


@pytest.mark.parametrize("problem", ["duplicate", "missing-title", "incomplete", "override"])
def test_bad_inventory_or_rule_cannot_publish_partial_intent(problem):
    hub, state = Hub(), {}
    run(hub, state)
    before = copy.deepcopy(state)
    hub.tables["media"] = [{"id": "a", "label": "A", "state": "Finished"}]
    if problem == "duplicate":
        hub.tables["media"] *= 2
    elif problem == "missing-title":
        del hub.tables["media"][0]["label"]
    elif problem == "incomplete":
        del hub.tables["work_items"]
    else:
        hub.tables["rules"][0]["config"] = {**CONFIG, "task_values": {"id": "override"}}
    with pytest.raises((ValueError, KeyError)):
        run(hub, state)
    assert state == before
    assert hub.tables.get("work_items", []) == []


def test_dry_run_never_saves_baseline_or_tasks():
    hub, state = Hub(), {}
    hub.dry_run = True
    run(hub, state)
    assert state == {} and hub.tables["work_items"] == []


def test_deleted_source_does_not_create_reminder_and_soft_deleted_rule_stops_new_plans():
    hub, state = Hub(), {}
    run(hub, state)
    hub.tables["media"] = [{"id": "a", "label": "A", "state": "Finished", "deleted_at": "gone"}]
    run(hub, state)
    hub.tables["rules"][0]["deleted_at"] = "gone"
    hub.tables["media"][0]["deleted_at"] = None
    run(hub, state)
    assert hub.tables["work_items"] == []


def test_lost_ack_recovers_even_after_rule_removed():
    hub, state = Hub(), {}
    run(hub, state)
    hub.tables["media"] = [{"id": "a", "label": "A", "state": "Finished"}]
    hub.fail = True
    with pytest.raises(TimeoutError):
        run(hub, state)
    hub.tables["rules"] = []
    hub.fail = False
    run(hub, state)
    assert len(hub.tables["work_items"]) == 1
    assert all(
        plan["complete"]
        for r in state["completion_reminders"].values()
        for plan in r["plans"].values()
    )


def test_source_rebinding_requires_a_new_rule_identity():
    hub, state = Hub(), {}
    run(hub, state)
    hub.tables["rules"][0]["config"] = {**CONFIG, "source_table": "different"}
    hub.tables["different"] = []
    with pytest.raises(ValueError):
        run(hub, state)


@pytest.mark.parametrize("enabled", [True, False])
def test_selected_rules_reach_the_real_daily_dispatch(monkeypatch, enabled):
    from datetime import datetime, timezone
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import app
    import core.dispatcher
    import core.hub
    import core.reconciler
    import core.table_mirror
    from core.config import Settings

    hub, journal = Hub(), {"high_water": "2030-01-01"}
    hub.tables.update(recurring_specs=[], cc_keepalive_cards=[])
    hub.requests = 0
    hub.refresh = lambda: None
    hub.save = lambda: None
    monkeypatch.setattr(core.hub, "HubClient", lambda *a, **k: hub)
    monkeypatch.setattr(core.table_mirror, "TableMirror", lambda *a, **k: hub)
    monkeypatch.setattr(core.dispatcher, "dispatch", lambda *a, **k: [])
    monkeypatch.setattr(core.reconciler, "reconcile", lambda *a, **k: ([], "2030-01-02"))
    settings = Settings(
        notion_api_token="synthetic",
        soma_hub_url="https://example.invalid",
        soma_hub_token="synthetic",
        soma_tasks_config=TASKS,
        soma_completion_rules_table="rules" if enabled else "",
    )
    now = datetime(2030, 1, 2, 12, tzinfo=timezone.utc)
    app._daily(settings, journal, now)
    hub.tables["media"] = [{"id": "new", "label": "New Film", "state": "Finished"}]
    app._daily(settings, journal, now)
    expected = ["Explore music from New Film, if interested"] if enabled else []
    assert [r["name"] for r in hub.tables["work_items"]] == expected


def test_missing_task_binding_stages_without_reading_or_saving():
    hub, state = Hub(), {}
    hub.tables = {}
    dispatch_completions(hub, state, "rules", None, TODAY)
    assert state == {} and hub.tables == {}


def test_operator_baseline_and_status_do_not_deliver_tasks_or_rerun_baseline():
    from core.completion_reminders import completion_control

    hub, state = Hub(), {}
    hub.tables["media"] = [{"id": "old", "label": "Old", "state": "Finished"}]
    result = completion_control(hub, state, "rules", TASKS, TODAY, "baseline")
    assert result["rules"] == [
        {"id": "rule-a", "baseline_finished": 1, "planned_tasks": 0, "pending_tasks": 0}
    ]
    assert hub.tables["work_items"] == []
    before = copy.deepcopy(state)
    hub.tables["media"].append({"id": "new", "label": "New", "state": "Finished"})
    assert (
        completion_control(hub, state, "rules", TASKS, TODAY, "status")["rules"] == result["rules"]
    )
    with pytest.raises(ValueError):
        completion_control(hub, state, "rules", TASKS, TODAY, "baseline")
    assert state == before and hub.tables["work_items"] == []


@pytest.mark.parametrize("action", ["delete", "activate"])
def test_operator_rejects_unknown_actions(action):
    from core.completion_reminders import completion_control

    hub, state = Hub(), {}
    with pytest.raises(ValueError):
        completion_control(hub, state, "rules", TASKS, TODAY, action)
    assert state == {} and hub.tables["work_items"] == []


def test_deployed_worker_baseline_uses_its_journal_without_running_daily_sweep(
    monkeypatch, tmp_path
):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import app
    import core.config
    import core.event_state
    import core.hub

    hub = Hub()
    hub.tables["media"] = [{"id": "old", "label": "Old", "state": "Finished"}]
    settings = core.config.Settings(
        notion_api_token="test-notion-token",
        soma_hub_url="https://example.invalid",
        soma_hub_token="synthetic",
        dry_run=False,
        soma_completion_rules_table="rules",
        soma_tasks_config={**TASKS, "time_zone": "UTC"},
    )
    original_lock = core.event_state.locked_state
    journal_path = tmp_path / "events.json"
    monkeypatch.setattr(core.config, "Settings", lambda: settings)
    monkeypatch.setattr(core.hub, "HubClient", lambda *a, **k: hub)
    monkeypatch.setattr(
        core.event_state, "locked_state", lambda *a, **k: original_lock(journal_path)
    )
    monkeypatch.setattr(
        app, "event_volume", SimpleNamespace(reload=lambda: None, commit=lambda: None)
    )
    raw = app.daily.get_raw_f()
    result = raw(completion_action="baseline")
    assert result["rules"][0]["baseline_finished"] == 1
    assert hub.tables["work_items"] == []
    saved = json.loads(journal_path.read_text())
    assert set(saved) == {"completion_reminders"}
    hub.tables = {}
    assert raw(completion_action="status")["rules"] == result["rules"]
    assert json.loads(journal_path.read_text()) == saved


def test_dated_rule_ignores_finished_imports_but_accepts_a_recent_watch_once():
    hub, state = Hub(), {}
    hub.tables["rules"][0]["config"] = {**CONFIG, "completion_date_column": "watched"}
    run(hub, state)
    hub.tables["media"] = [
        {"id": "new", "label": "Undated Import", "state": "Finished"},
        {"id": "old", "label": "Historical Import", "state": "Finished", "watched": "2029-12-31"},
        {"id": "future", "label": "Future", "state": "Finished", "watched": "2030-01-04"},
    ]
    day = date(2030, 1, 3)
    dispatch_completions(hub, state, "rules", TASKS, day)
    assert hub.tables["work_items"] == []
    hub.tables["media"][0]["watched"] = "2030-01-03"
    dispatch_completions(hub, state, "rules", TASKS, day)
    dispatch_completions(hub, state, "rules", TASKS, day)
    assert [row["name"] for row in hub.tables["work_items"]] == [
        "Explore music from Undated Import, if interested",
    ]


def test_adding_date_policy_on_existing_rule_does_not_backfill():
    hub, state = Hub(), {}
    run(hub, state)
    original_binding = copy.deepcopy(state["completion_reminders"]["rule-a"]["binding"])
    hub.tables["rules"][0]["config"] = {**CONFIG, "completion_date_column": "watched"}
    hub.tables["media"] = [
        {"id": "old", "label": "Historical", "state": "Finished", "watched": "2029-12-31"},
        {"id": "new", "label": "Recent", "state": "Finished", "watched": "2030-01-01"},
    ]
    run(hub, state)
    assert state["completion_reminders"]["rule-a"]["binding"] == original_binding
    assert [row["name"] for row in hub.tables["work_items"]] == [
        "Explore music from Recent, if interested",
    ]
