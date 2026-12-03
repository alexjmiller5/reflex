"""Data-source ids + the recurring-spec model and row loaders.

The specs themselves are DATA, not code: they live in the soma tables
`recurring_specs` and `cc_keepalive_cards` (one row per spec/card, edited via
`soma sql`, served by the hub) and are loaded at dispatch time. Disabling a
spec = soft-deleting its row (`SET deleted_at = updated_at`); re-enabling =
clearing `deleted_at`. This file only ships the shape and validation.
"""

import json
from dataclasses import dataclass
from datetime import date

TASKS = "77ef5074-aa23-468a-b5fb-2692e78184db"
PROJECTS = "30703953-a8af-8041-94b9-000b187b5b36"
SYNAPSE = "2b103953-a8af-8062-971a-000b0e200122"

KEEPALIVE_INACTIVE_DAYS = 365


@dataclass(frozen=True)
class TaskTemplate:
    title: str
    tags: tuple[str, ...]
    priority: str
    due_offset_days: int = 0
    links: str = ""
    notes: str = ""
    blocked_by_prev: bool = False
    key: str = ""  # stable template identity required by the Soma writer
    lane: str = ""  # who does the task (the tasks lane column); blank = untriaged


@dataclass(frozen=True)
class RecurringSpec:
    key: str
    mode: str  # "relative" | "fixed"
    anchor: date
    match_titles: tuple[str, ...]
    templates: tuple[TaskTemplate, ...]
    interval_months: int = 0
    interval_days: int = 0
    gift_recipients: tuple[str, ...] = ()


@dataclass(frozen=True)
class KeepaliveCard:
    name: str  # display name, shown in the task title
    account_id: str  # soma accounts.id; its txns_<source> rows are the activity


def cc_keepalive_title(account):
    return (
        f"My {account} card has no transactions in the past year (per my Transactions "
        "DB) - verify in the bank app, then make a small ~$5 charge (reload Amazon "
        "balance or put a bill on it) so it doesn't get closed for inactivity"
    )


SPEC_COLUMNS = (
    "key",
    "mode",
    "anchor",
    "interval_months",
    "interval_days",
    "match_titles",
    "templates",
    "gift_recipients",
    "deleted_at",
)
CARD_COLUMNS = ("name", "account_id", "deleted_at")


def load_recurring(rows) -> tuple[RecurringSpec, ...]:
    """soma `recurring_specs` rows -> validated specs.

    Raises on any malformed row so the daily run fails loudly (Modal emails
    on a failed schedule) instead of silently skipping an automation.
    """
    specs = []
    for r in rows:
        if r.get("deleted_at"):
            continue
        recipients = r["gift_recipients"]
        spec = RecurringSpec(
            key=r["key"],
            mode=r["mode"],
            anchor=date.fromisoformat(r["anchor"]),
            match_titles=tuple(json.loads(r["match_titles"])),
            templates=tuple(
                TaskTemplate(**t | {"tags": tuple(t["tags"])}) for t in json.loads(r["templates"])
            ),
            interval_months=r["interval_months"] or 0,
            interval_days=r["interval_days"] or 0,
            gift_recipients=() if recipients is None else tuple(json.loads(recipients)),
        )
        valid = (
            spec.mode in ("relative", "fixed")
            and (spec.interval_months or spec.interval_days)
            and ((spec.templates and spec.match_titles) or spec.gift_recipients)
        )
        if not valid:
            raise ValueError(f"invalid recurring_specs row {spec.key!r}")
        keys = [t.key for t in spec.templates]
        if "" in keys or len(set(keys)) != len(keys):
            raise ValueError(
                f"recurring_specs row {spec.key!r} needs a unique stable key per template"
            )
        specs.append(spec)
    return tuple(specs)


def load_cards(rows) -> tuple[KeepaliveCard, ...]:
    """soma `cc_keepalive_cards` rows -> cards; a live row without an
    account_id fails the run rather than dropping out of the keepalive."""
    cards = []
    for r in rows:
        if r.get("deleted_at"):
            continue
        if not r.get("account_id"):
            raise ValueError(f"cc_keepalive_cards row {r['name']!r} has no account_id")
        cards.append(KeepaliveCard(r["name"], r["account_id"]))
    return tuple(cards)
