"""Modal deployment shim - ALL infrastructure lives here, as code.

Business logic stays in src/core/ (plain Python, no Modal imports) so the
same package runs on the mac mini, in tests, or anywhere else. This file
only maps that logic onto Modal: image, secrets, endpoints, schedules.
"""

import json

import modal
from fastapi import HTTPException, Request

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

# High-water mark for the reconciler's "since" window, persisted across runs.
state = modal.Dict.from_name(f"{APP_NAME}-state", create_if_missing=True)
event_volume = modal.Volume.from_name(f"{APP_NAME}-events", create_if_missing=True)


# Retries absorb transient Notion/hub 5xx blips (one 500 used to cost the whole
# day). Safe because a rerun is idempotent: dispatch skips tasks that already
# exist and the high-water mark only advances on a clean finish.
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
        s.soma_tasks_config is not None
        or s.soma_season_reminders_config is not None
        or bool(s.notion_tasks_place_tags)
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
            consumer = SomaEventConsumer(hub, journal, s.soma_event_policy)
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
    """Recurring dispatch and remaining Notion compliance, once per due day."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from core.dispatcher import dispatch
    from core.handlers import EVENT_DBS
    from core.hub import HubClient
    from core.notion import NotionClient
    from core.reconciler import reconcile
    from core.registry import CARD_COLUMNS, SPEC_COLUMNS, load_cards, load_recurring
    from core.table_mirror import TableMirror

    notion = NotionClient(s.notion_api_token, dry_run=s.dry_run) if s.notion_api_token else None
    today = now.astimezone(ZoneInfo("America/New_York")).date()

    hub = HubClient(s.soma_hub_url, s.soma_hub_token, dry_run=s.dry_run)
    # Every hub read below comes from the mirror: one cursor request when quiet.
    hub = TableMirror(hub, "/state/tables.json", today=today, commit=event_volume.commit)
    hub.refresh()
    recurring = load_recurring(hub.pull_rows("recurring_specs", SPEC_COLUMNS))
    cards = load_cards(hub.pull_rows("cc_keepalive_cards", CARD_COLUMNS))
    for line in dispatch(
        notion, today, recurring, cards, hub, task_config=s.soma_tasks_config, state=journal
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
    hub.save()
    print(f"daily reads: {hub.requests} hub requests")

    since = (
        journal.get("high_water")
        or state.get("high_water")
        or (now - timedelta(days=1)).isoformat()
    )
    sources = EVENT_DBS - set(s.retired_notion_sources)
    logs, mark = reconcile(notion, sources, since, now, place_tags=s.place_tags)
    for line in logs:
        print(line)
    if mark is None:
        # Some DB was unreachable: keep the window open so the next run
        # re-sweeps it, and fail loudly (Modal emails on a failed schedule)
        # rather than silently under-reporting compliance.
        raise RuntimeError("reconciler could not sweep every database - see SWEEP FAILED above")
    if not s.dry_run:
        journal["high_water"] = mark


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


# max_containers bounds the cost of a flood: signature checking happens in
# our container (Notion cannot send Modal proxy-auth headers), so unlike
# synapse's proxy-authed endpoints, junk requests are not rejected at the edge.
@app.function(image=image, secrets=secrets, min_containers=0, max_containers=8)
@modal.fastapi_endpoint(method="POST")
async def notion_webhook(request: Request):
    from datetime import datetime, timezone

    from core.config import Settings
    from core.handlers import handle_event, handshake_token, verify_signature
    from core.notion import NotionClient

    s = Settings()
    if not s.notion_api_token:
        return {"ok": True, "ignored": "notion_disabled"}
    body = await request.body()
    payload = json.loads(body)
    token = handshake_token(payload, s.notion_webhook_secret)
    if token:  # one-time subscription handshake: surface it in logs
        print(f"NOTION VERIFICATION TOKEN: {token}")
        return {"ok": True}
    if not verify_signature(
        body, request.headers.get("X-Notion-Signature", ""), s.notion_webhook_secret
    ):
        raise HTTPException(status_code=401)
    notion = NotionClient(s.notion_api_token, dry_run=s.dry_run)
    now = datetime.now(timezone.utc)
    # Notion sends one event per delivery (not a batch under "events" -
    # pinned against the docs 2026-08-20; "batched" in their docs means
    # multiple rapid edits get coalesced into fewer events upstream, not
    # multiple events per HTTP request).
    logs = handle_event(
        payload,
        notion,
        now,
        notion.me(),
        place_tags=s.place_tags,
        retired_sources=s.retired_notion_sources,
    )
    print(logs)
    return {"ok": True, "handled": len(logs)}
