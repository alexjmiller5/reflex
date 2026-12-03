import copy
import json

import httpx
import pytest

from core.config import Settings
from core.handlers import EVENT_DBS
from core.hub import HubClient
from core.preferences import compare_preferences, resolve_preferences
from test_season_reminders import CONFIG as SEASON, TODAY, Hub as SeasonHub, episode
from test_soma_dispatch import CONFIG as TASK, Hub as TaskHub, run as run_tasks
from core.season_reminders import dispatch_seasons


def settings(**overrides):
    return Settings(
        **{
            "soma_hub_url": "https://hub.example",
            "soma_hub_token": "fixture-token",
            "notion_retired_sources": ",".join(sorted(EVENT_DBS)),
            "soma_tasks_config": copy.deepcopy(TASK),
            **overrides,
        }
    )


def rows(season=None):
    return [
        {
            "id": "task-binding",
            "kind": "Task Binding",
            "deleted_at": None,
            "config": {"v": 1, "binding": copy.deepcopy(TASK)},
        },
        {
            "id": "season-reminders",
            "kind": "Season Reminders",
            "deleted_at": None,
            "config": json.dumps(
                {"v": 1, "enabled": False}
                if season is None
                else {
                    "v": 1,
                    "enabled": True,
                    "binding": copy.deepcopy(season),
                }
            ),
        },
    ]


def hub(monkeypatch, records, *, cursor=None, status=200):
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(status, json={"rows": records, "next_cursor": cursor})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(respond))
    return HubClient("https://hub.example", "fixture-token"), requests


def test_default_keeps_environment_without_touching_the_hub():
    current = settings()
    assert resolve_preferences(current, object()) is current


def test_comparison_uses_exact_read_projection_and_only_returns_match_flags(monkeypatch):
    client, requests = hub(monkeypatch, rows(SEASON))
    current = settings(soma_season_reminders_config={**SEASON, "title_prefixes": ["private"]})
    assert compare_preferences(current, client) == {
        "task_binding_matches": True,
        "season_reminders_match": False,
    }
    assert requests == [
        (
            "POST",
            "/v1/rows/pull",
            {
                "table": "reflex_preferences",
                "columns": ["id", "kind", "config", "deleted_at"],
                "limit": 3,
            },
        )
    ]


def test_soma_resolves_even_after_environment_config_is_removed(monkeypatch):
    client, requests = hub(monkeypatch, rows())
    current = settings(soma_preferences_source="soma", soma_tasks_config=None)
    resolved = resolve_preferences(current, client)
    assert resolved.soma_tasks_config == TASK and resolved.soma_season_reminders_config is None
    assert current.soma_tasks_config is None and len(requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "duplicate",
        "tombstone",
        "kind",
        "version",
        "bad JSON",
        "numeric enabled",
        "bad columns",
        "bad template",
        "pagination",
        "refusal",
    ],
)
def test_soma_mode_fails_closed_without_returning_the_environment(monkeypatch, failure):
    records = rows(SEASON)
    if failure == "missing":
        records.pop()
    elif failure == "duplicate":
        records[1] = records[0]
    elif failure == "tombstone":
        records[0]["deleted_at"] = ""
    elif failure == "kind":
        records[0]["kind"] = "Season Reminders"
    elif failure == "version":
        records[0]["config"]["v"] = True
    elif failure == "bad JSON":
        records[1]["config"] = "fixture-private"
    elif failure == "numeric enabled":
        records[1]["config"] = {"v": 1, "enabled": 1, "binding": SEASON}
    elif failure == "bad columns":
        records[0]["config"]["binding"]["columns"]["due"] = "id"
    elif failure == "bad template":
        records[1]["config"] = {
            "v": 1,
            "enabled": True,
            "binding": {**SEASON, "title_template": "{fixture_private}"},
        }
    client, requests = hub(
        monkeypatch,
        records,
        cursor="unexpected" if failure == "pagination" else None,
        status=403 if failure == "refusal" else 200,
    )
    with pytest.raises(ValueError, match="preferences") as error:
        resolve_preferences(settings(soma_preferences_source="soma"), client)
    assert "fixture_private" not in str(error.value)
    assert len(requests) == 1


def test_verify_only_returns_before_modal_volume_and_keeps_payloads_private(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import app
    import core.config
    import core.hub

    client, requests = hub(monkeypatch, rows())
    monkeypatch.setattr(core.config, "Settings", lambda: settings(soma_preferences_source="verify"))
    monkeypatch.setattr(core.hub, "HubClient", lambda *a, **k: client)
    monkeypatch.setattr(
        app,
        "event_volume",
        SimpleNamespace(
            reload=lambda: pytest.fail("comparison must not touch the journal volume"),
        ),
    )
    assert app.daily.get_raw_f()() == {"task_binding_matches": True, "season_reminders_match": True}
    assert len(requests) == 1


def test_soma_switch_reuses_frozen_task_ids_and_season_baseline(monkeypatch):
    task_hub, task_state = TaskHub(), {}
    task_hub.fail_id = 2
    with pytest.raises(httpx.TimeoutException):
        run_tasks(task_hub, task_state)
    attempted_ids = [row["id"] for row in task_hub.inserts]
    season_hub, season_state = SeasonHub(), {}
    season_hub.tables["episodes"] = [episode("old", status="Watched")]
    season_hub.tables[TASK["table"]] = []
    dispatch_seasons(season_hub, season_state, SEASON, TASK, TODAY)
    client, _ = hub(monkeypatch, rows(SEASON))
    resolved = resolve_preferences(settings(soma_preferences_source="soma"), client)
    run_tasks(task_hub, task_state, config=resolved.soma_tasks_config)
    run_tasks(task_hub, task_state, config=resolved.soma_tasks_config)
    assert list(task_hub.rows) == attempted_ids and len(task_hub.inserts) == 3
    dispatch_seasons(
        season_hub,
        season_state,
        resolved.soma_season_reminders_config,
        resolved.soma_tasks_config,
        TODAY,
    )
    assert season_hub.writes == []


def test_soma_switch_preserves_existing_adoption(monkeypatch):
    task_hub, task_state = TaskHub(), {}
    task_hub.rows["legacy"] = {
        "id": "legacy",
        "label": "Edited title",
        "state": "Completed",
        "due": "2026-01-01",
        "finished": None,
        "deleted_at": None,
    }
    config = copy.deepcopy(TASK)
    config["adoptions"] = [
        {
            "spec_key": "series-1",
            "occurrence": "2026-01-01",
            "template_key": "prepare",
            "target_id": "legacy",
        },
    ]
    run_tasks(task_hub, task_state, config=config)
    prior = copy.deepcopy(task_state["recurrence_adoptions"])
    records = rows()
    records[0]["config"]["binding"] = config
    client, _ = hub(monkeypatch, records)
    resolved = resolve_preferences(settings(soma_preferences_source="soma"), client)
    run_tasks(task_hub, task_state, config=resolved.soma_tasks_config)
    assert task_state["recurrence_adoptions"] == prior
    assert task_hub.rows["legacy"]["label"] == "Edited title"
    assert len(task_hub.rows) == 2 and len(task_hub.inserts) == 1


def test_invalid_soma_configuration_fails_before_opening_modal_journal(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import app
    import core.config
    import core.hub

    client, requests = hub(monkeypatch, rows()[:1])
    monkeypatch.setattr(core.config, "Settings", lambda: settings(soma_preferences_source="soma"))
    monkeypatch.setattr(core.hub, "HubClient", lambda *a, **k: client)
    monkeypatch.setattr(
        app,
        "event_volume",
        SimpleNamespace(
            reload=lambda: pytest.fail("invalid preferences must fail before the volume reload"),
        ),
    )
    with pytest.raises(ValueError, match="invalid Reflex preferences"):
        app.daily.get_raw_f()()
    assert len(requests) == 1
