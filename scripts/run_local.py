"""Run the daily dispatch logic locally, no Modal - for a dry-run sanity
check before deploying. Uses an in-memory journal.

Usage: PYTHONPATH=src DRY_RUN=true op run --env-file=.env.tpl -- uv run scripts/run_local.py
(also wired as `just run-local`, which sets PYTHONPATH=src automatically -
plain `uv run` doesn't apply pytest's pythonpath config, so `core` isn't
importable without it)
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from core.config import Settings
from core.completion_reminders import dispatch_completions
from core.dispatcher import dispatch
from core.hub import HubClient
from core.preferences import compare_preferences, resolve_preferences
from core.registry import CARD_COLUMNS, SPEC_COLUMNS, load_cards, load_recurring
from core.season_reminders import dispatch_seasons


def main() -> None:
    s = Settings()
    hub = HubClient(s.soma_hub_url, s.soma_hub_token, dry_run=s.dry_run)
    if s.soma_preferences_source == "verify":
        print(compare_preferences(s, hub))
        return
    s = resolve_preferences(s, hub)
    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    journal = {}  # throwaway: the deployed journal lives on the Modal Volume

    recurring = load_recurring(hub.pull_rows("recurring_specs", SPEC_COLUMNS))
    cards = load_cards(hub.pull_rows("cc_keepalive_cards", CARD_COLUMNS))
    for line in dispatch(
        today, recurring, cards, hub, task_config=s.soma_tasks_config, state=journal
    ):
        print(line)
    if s.soma_season_reminders_config is not None:
        for line in dispatch_seasons(
            hub, journal, s.soma_season_reminders_config, s.soma_tasks_config, today
        ):
            print(line)

    if s.soma_completion_rules_table:
        for line in dispatch_completions(
            hub, journal, s.soma_completion_rules_table, s.soma_tasks_config, today
        ):
            print(line)


if __name__ == "__main__":
    main()
