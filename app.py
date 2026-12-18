"""Modal deployment shim - ALL infrastructure lives here, as code.

Business logic stays in src/core/ (plain Python, no Modal imports) so the
same package runs on the mac mini, in tests, or anywhere else. This file
only maps that logic onto Modal: image, secrets, endpoints, schedules.
"""

import json

import modal

APP_NAME = "reflex"  # also the Modal secret name (see justfile sync-secrets)

app = modal.App(APP_NAME)

image = (
    modal.Image.debian_slim(python_version="3.13")
    .uv_sync(extra_options="--no-dev")  # reads pyproject.toml + uv.lock; skip dev group
    # add_local_dir, NOT add_local_python_source: the latter can't resolve
    # packages under src/ layout, and this also carries non-.py data files.
    .add_local_dir("src/core", remote_path="/root/core", ignore=["**/__pycache__"])
)

secrets = [modal.Secret.from_name(APP_NAME)]
TICK_MINUTES = 10  # between them the tick listens on the hub's wake socket

event_volume = modal.Volume.from_name(f"{APP_NAME}-events", create_if_missing=True)


# Daily dispatch is idempotent, so retries can recover transient hub errors.
@app.function(
    image=image,
    secrets=secrets,
    schedule=modal.Cron(f"*/{TICK_MINUTES} * * * *"),
    volumes={"/state": event_volume},
    max_containers=1,
    timeout=900,
    retries=modal.Retries(max_retries=2, initial_delay=60.0),
)
def daily(
    seed: dict | None = None,
    renames: dict | None = None,
    previous_policy: dict | None = None,
    completion_action: str | None = None,
    preferences_check: bool = False,
    manual: bool = False,
):
    """Single serialized tick: drain, daily work when due (11:30 UTC), then
    listen on the hub's wake socket until just before the next tick.

    The optional seed is an operator-supplied reconciled subscription baseline,
    installed through this same serialized function before consumer activation.
    Optional renames ({table: {old: new}}) adopt the deployed policy after the
    hub renamed watched columns of the same subscription.
    Manual CLI runs suppress the production heartbeat.
    """
    from datetime import datetime, timedelta, timezone

    from core.config import Settings
    from core.event_state import locked_state
    from core.hub import HubClient
    from core.preferences import compare_preferences, resolve_preferences
    from core.soma_events import (
        SomaEventConsumer,
        adopt_creation_policy,
        adopt_policy,
        listen,
        seed_projection,
    )
    from core.tick import note_backlog, run_tick

    s = Settings()
    hub = HubClient(s.soma_hub_url, s.soma_hub_token, dry_run=s.dry_run)
    if preferences_check or s.soma_preferences_source == "verify":
        return compare_preferences(s, hub)
    legacy_preferences = (
        s.soma_tasks_config is not None or s.soma_season_reminders_config is not None
    )
    s = resolve_preferences(s, hub)
    legacy_status = "configured" if legacy_preferences else "absent"
    print(f"preferences source: {s.soma_preferences_source}; legacy preferences: {legacy_status}")
    now = datetime.now(timezone.utc)
    event_volume.reload()  # No open volume handles until after this call.
    with locked_state("/state/events.json", commit=event_volume.commit) as journal:
        if completion_action is not None:
            from zoneinfo import ZoneInfo

            from core.completion_reminders import completion_control

            today = now.date()
            if completion_action == "baseline" and s.soma_tasks_config is not None:
                today = now.astimezone(ZoneInfo(s.soma_tasks_config["time_zone"])).date()
            return completion_control(
                hub,
                journal,
                s.soma_completion_rules_table,
                s.soma_tasks_config,
                today,
                completion_action,
            )
        if seed is not None:
            if s.dry_run or s.soma_event_policy is None:
                raise ValueError("seeding requires a configured, non-dry-run subscription")
            status = hub.subscription_status(s.soma_event_policy["subscription_id"])
            if int(status["acked_seq"]) != int(seed["through_seq"]):
                raise ValueError("seed checkpoint must equal the acknowledged subscription cursor")
            seed_projection(
                journal, s.soma_event_policy, seed["tables"], through_seq=seed["through_seq"]
            )
            return {"seeded": True, "through_seq": seed["through_seq"]}
        if previous_policy is not None:
            if s.dry_run or s.soma_event_policy is None:
                raise ValueError("adoption requires a configured, non-dry-run subscription")
            old = SomaEventConsumer(hub, journal, previous_policy)
            result = old.drain(now + timedelta(seconds=40))
            if result["incomplete"]:
                raise ValueError("drain incomplete; retry adoption before normal ticks")
            status = hub.subscription_status(s.soma_event_policy["subscription_id"])
            adopt_creation_policy(journal, s.soma_event_policy, previous_policy, status)
            return {"adopted_creation_policy": True, "through_seq": status["acked_seq"]}
        if renames is not None:
            if s.dry_run or s.soma_event_policy is None:
                raise ValueError("adoption requires a configured, non-dry-run subscription")
            status = hub.subscription_status(s.soma_event_policy["subscription_id"])
            adopt_policy(journal, s.soma_event_policy, status["sources"], renames)
            return {"adopted": True, "renames": renames}

        consumer = None
        if s.soma_event_policy is not None:
            consumer = SomaEventConsumer(
                hub,
                journal,
                s.soma_event_policy,
                retired_dates=(s.soma_tasks_config or {}).get("retired_dates"),
            )
        latest = None

        def report(result):
            nonlocal latest
            print(result)
            latest = result
            return result["incomplete"] and not s.dry_run

        def consume():
            return consumer is not None and report(consumer.drain(now + timedelta(seconds=40)))

        result = run_tick(
            journal, now, lambda: _daily(s, journal, now), consume=consume, dry_run=s.dry_run
        )
        if result["daily"] and not (s.dry_run or manual):
            _ping_daily(s.daily_healthcheck_url.get_secret_value())
        if consumer is not None:
            # Stops a minute before the next tick, so a last drain (up to 40 s)
            # never overlaps it, even across a redeploy. That tick's first drain
            # covers the gap.
            until = now.replace(second=0, microsecond=0) + timedelta(
                minutes=TICK_MINUTES - now.minute % TICK_MINUTES, seconds=-60
            )
            last = listen(
                consumer, hub.changes_socket, until, now=lambda: datetime.now(timezone.utc)
            )
            if last is not None:
                report(last)
            if not s.dry_run:
                # A burst the drains could not finish waits for the next tick;
                # only work still pending after half an hour fails the run.
                note_backlog(journal, latest["incomplete"], datetime.now(timezone.utc))
        print(f"tick: {hub.requests} hub requests")
        return result


def _ping_daily(url):
    if not url:
        return

    from contextlib import closing
    from http.client import HTTPException, HTTPSConnection
    from urllib.parse import urlsplit

    try:
        check = urlsplit(url)
        if check.scheme != "https" or not check.hostname:
            raise ValueError("daily healthcheck requires an HTTPS URL")
        target = check.path or "/"
        if check.query:
            target += "?" + check.query
        # The check URL is a credential. This transport neither logs it nor follows redirects.
        with closing(HTTPSConnection(check.hostname, check.port, timeout=5)) as connection:
            connection.request("POST", target)
            if not 200 <= connection.getresponse().status < 300:
                raise HTTPException("daily healthcheck rejected the heartbeat")
    except (OSError, HTTPException, ValueError):
        # The daily marker is already committed. Monitoring cannot replay the work.
        print("Daily Healthchecks.io heartbeat failed")


def _daily(s, journal, now):
    """Dispatch scheduled Soma work once per due day."""
    from zoneinfo import ZoneInfo

    from core.dispatcher import dispatch
    from core.hub import HubClient
    from core.registry import CARD_COLUMNS, SPEC_COLUMNS, load_cards, load_recurring
    from core.table_mirror import TableMirror

    today = now.astimezone(ZoneInfo("America/New_York")).date()

    hub = HubClient(s.soma_hub_url, s.soma_hub_token, dry_run=s.dry_run)
    # Every hub read below comes from the mirror: one cursor request when quiet.
    hub = TableMirror(hub, "/state/tables.json", today=today, commit=event_volume.commit)
    hub.refresh()
    recurring = load_recurring(hub.pull_rows("recurring_specs", SPEC_COLUMNS))
    cards = load_cards(hub.pull_rows("cc_keepalive_cards", CARD_COLUMNS))
    for line in dispatch(
        today, recurring, cards, hub, task_config=s.soma_tasks_config, state=journal
    ):
        print(line)

    if s.soma_season_reminders_config is not None:
        from core.season_reminders import dispatch_seasons

        # Stays staged (logs only) until SOMA_TASKS_CONFIG selects the Tasks binding.
        for line in dispatch_seasons(
            hub, journal, s.soma_season_reminders_config, s.soma_tasks_config, today
        ):
            print(line)
    if s.soma_completion_rules_table:
        from core.completion_reminders import dispatch_completions

        for line in dispatch_completions(
            hub, journal, s.soma_completion_rules_table, s.soma_tasks_config, today
        ):
            print(line)
    from core.loan_reminders import dispatch_loans

    for line in dispatch_loans(hub, s.soma_tasks_config, today):
        print(line)
    hub.save()
    print(f"daily reads: {hub.requests} hub requests")


@app.local_entrypoint()
def completion_reminders(action: str = "status"):
    """Inspect delivery or initialize its first baseline in the existing serialized worker."""
    worker = modal.Function.from_name(APP_NAME, "daily")
    print(worker.remote(completion_action=action))


@app.local_entrypoint()
def verify_preferences():
    """Compare Soma and environment preferences without opening the journal."""
    worker = modal.Function.from_name(APP_NAME, "daily")
    print(worker.remote(preferences_check=True))


@app.local_entrypoint()
def seed_events(seed_file: str):
    """Install a private reconciled baseline via the serialized deployed worker."""
    from pathlib import Path

    seed = json.loads(Path(seed_file).read_text())
    # Resolve the deployed function, not a second ephemeral writer deployment.
    worker = modal.Function.from_name(APP_NAME, "daily")
    print(worker.remote(seed=seed))


@app.local_entrypoint()
def adopt_renames(renames: str):
    """After the hub renamed watched columns: adopt the deployed policy, e.g.
    --renames '{"tasks": {"completed_date": "closed_date"}}'."""
    worker = modal.Function.from_name(APP_NAME, "daily")
    print(worker.remote(renames=json.loads(renames)))


@app.local_entrypoint()
def adopt_creation_rules(previous_policy_file: str):
    """Apply changed creation rules using the previous private runtime policy."""
    from pathlib import Path

    previous = json.loads(Path(previous_policy_file).read_text())
    worker = modal.Function.from_name(APP_NAME, "daily")
    print(worker.remote(previous_policy=previous))
