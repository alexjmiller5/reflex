import datetime as clock
import http.client
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.event_state import locked_state

PING = "https://heartbeat.example.invalid/reflex-daily"
DUE = "2030-01-02"


@pytest.fixture
def worker(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import app
    import core.config
    import core.event_state
    import core.hub
    import core.soma_events

    journal_path = tmp_path / "events.json"
    options = SimpleNamespace(
        notion_api_token="fixture",
        soma_hub_url="https://example.invalid",
        soma_hub_token="fixture",
        soma_event_policy=None,
        backlog=False,
        dry_run=False,
        commit_fails=False,
        ping_fails=False,
        http_status=200,
        url=PING,
        now=datetime(2030, 1, 2, 11, 30, tzinfo=timezone.utc),
    )
    events = []

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return options.now.astimezone(tz)

    settings_class = core.config.Settings

    def settings():
        monkeypatch.setenv("DAILY_HEALTHCHECK_URL", options.url)
        return settings_class(
            notion_api_token=options.notion_api_token,
            soma_hub_url=options.soma_hub_url,
            soma_hub_token=options.soma_hub_token,
            soma_event_policy=options.soma_event_policy,
            dry_run=options.dry_run,
        )

    def commit():
        if options.commit_fails:
            raise OSError("volume commit failed")
        events.append(("commit", json.loads(journal_path.read_text()).get("daily_success")))

    def connection(host, port, *, timeout):
        assert host == "heartbeat.example.invalid" and port is None and timeout <= 5

        def request(method, target):
            assert method == "POST" and target == "/reflex-daily"
            events.append(("ping", PING))
            assert events[-2] == ("commit", DUE)
            if options.ping_fails:
                raise OSError(f"could not reach {PING}")

        return SimpleNamespace(
            request=request,
            getresponse=lambda: SimpleNamespace(status=options.http_status),
            close=lambda: None,
        )

    monkeypatch.setattr(clock, "datetime", FixedClock)
    monkeypatch.setattr(core.config, "Settings", settings)
    monkeypatch.setattr(
        core.hub, "HubClient", lambda *a, **kw: SimpleNamespace(requests=0, changes_socket=None)
    )
    monkeypatch.setattr(
        core.event_state, "locked_state", lambda _path, **kw: locked_state(journal_path, **kw)
    )
    monkeypatch.setattr(app, "event_volume", SimpleNamespace(reload=lambda: None, commit=commit))
    monkeypatch.setattr(app, "_daily", lambda *a: events.append(("daily",)))
    monkeypatch.setattr(http.client, "HTTPSConnection", connection)
    monkeypatch.setattr(
        core.soma_events,
        "SomaEventConsumer",
        lambda *a: SimpleNamespace(
            drain=lambda *a: {"incomplete": options.backlog},
        ),
    )
    monkeypatch.setattr(core.soma_events, "listen", lambda *a, **kw: None)
    return SimpleNamespace(
        options=options, events=events, run=app.daily.get_raw_f(), journal_path=journal_path
    )


def test_scheduled_heartbeat_follows_durable_daily_success_once(worker):
    assert worker.run() == {"daily": True}
    assert worker.run() == {"daily": False}
    assert worker.events == [("daily",), ("commit", DUE), ("ping", PING)]


@pytest.mark.parametrize("mode", ["ordinary", "dry-run", "manual", "backlog", "disabled"])
def test_ticks_without_scheduled_committed_daily_work_do_not_ping(worker, mode):
    if mode == "ordinary":
        worker.options.now = worker.options.now.replace(hour=11, minute=20)
    elif mode == "dry-run":
        worker.options.dry_run = True
    elif mode == "backlog":
        worker.options.soma_event_policy = {
            "subscription_id": "fixture",
            "tables": {"tasks": {"creation_defaults": {"priority": "High"}}},
        }
        worker.options.backlog = True
    elif mode == "disabled":
        worker.options.url = ""
    kwargs = {"manual": True} if mode == "manual" else {}
    worker.run(**kwargs)
    assert all(event[0] != "ping" for event in worker.events)


def test_failed_daily_commit_does_not_ping(worker):
    worker.options.commit_fails = True
    with pytest.raises(OSError, match="volume commit failed"):
        worker.run()
    assert worker.events == [("daily",)]


@pytest.mark.parametrize("failure", ["server", "network"])
def test_ping_failure_does_not_retry_daily_work_or_print_its_secret(worker, failure, capsys):
    worker.options.ping_fails = failure == "network"
    worker.options.http_status = 503 if failure == "server" else 200
    assert worker.run() == {"daily": True}
    assert worker.run() == {"daily": False}
    assert worker.events == [("daily",), ("commit", DUE), ("ping", PING)]
    assert PING not in capsys.readouterr().out
