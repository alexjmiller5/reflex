"""Daily dispatcher: evaluate recurring specs, create what's due."""

from dataclasses import replace
from datetime import timedelta

from core.registry import (
    KEEPALIVE_INACTIVE_DAYS,
    TaskTemplate,
)


def recent_card_activity(hub, cards, today):
    """{account_id: True if the card has a transaction in the keepalive window}.

    Finance lives in soma: each card's account names its txns_<source>
    table. Synthetic (opening-balance) and soft-deleted rows are not activity.
    An unknown account fails the run - read as inactivity it would create
    bogus tasks for every card.
    """
    if not cards:
        return {}
    sources = {
        r["id"]: r["source"]
        for r in hub.pull_rows("accounts", ("id", "source", "deleted_at"))
        if not r.get("deleted_at")
    }
    missing = [c.account_id for c in cards if c.account_id not in sources]
    if missing:
        raise RuntimeError(
            f"cc-keepalive: no live soma accounts row for {missing} - "
            f"fix account_id in the cc_keepalive_cards table"
        )
    cutoff = (today - timedelta(days=KEEPALIVE_INACTIVE_DAYS)).isoformat()
    activity = {}
    for card in cards:
        rows = hub.pull_rows(
            f"txns_{sources[card.account_id]}",
            ("id", "account_id", "date", "synthetic", "deleted_at"),
            where={"account_id": card.account_id},
        )
        activity[card.account_id] = any(
            r["account_id"] == card.account_id
            and not r.get("deleted_at")
            and not r.get("synthetic")
            and r["date"] >= cutoff
            for r in rows
        )
    return activity


def _hydrate_recipients(spec, hub):
    """Build the Christmas templates from live people rows.

    People's names are personal data and are not stored in this repo - the
    spec row holds people ids, so the names come from the soma `people`
    table at run time. Returns the spec with templates/match_titles filled in,
    plus each recipient's full name for the gift row.
    """
    names = {
        r["id"]: r["name"]
        for r in hub.pull_rows("people", ("id", "name", "deleted_at"))
        if not r.get("deleted_at")
    }
    templates, full_names = [], {}
    for person_id in spec.gift_recipients:
        if person_id not in names:
            raise RuntimeError(
                f"{spec.key}: no live soma people row for recipient id {person_id} - "
                f"fix gift_recipients on the recurring_specs row (people ids are dashless)"
            )
        full = names[person_id]
        full_names[person_id] = full
        name = full.split()[0]
        templates.append(
            TaskTemplate(
                title=f"Brainstorm and come up with an idea for {name}'s Christmas Gift",
                key=person_id + ":brainstorm",
                tags=("Gifts",),
                priority="High",
            )
        )
        templates.append(
            TaskTemplate(
                title=f"Buy {name}'s Christmas Gift",
                key=person_id + ":buy",
                tags=("Gifts",),
                priority="High",
                due_offset_days=30,
                blocked_by_prev=True,
            )
        )
    configured = {template.key: template for template in spec.templates}
    for i, template in enumerate(templates):
        if template.key in configured:
            override = configured[template.key]
            person_id = template.key.rsplit(":", 1)[0]
            templates[i] = replace(
                override,
                title=override.title.replace("{name}", full_names[person_id]),
                notes=override.notes.replace("{name}", full_names[person_id]).replace(
                    "{person_id}", person_id
                ),
            )
    hydrated = replace(
        spec,
        templates=tuple(templates),
        match_titles=tuple(t.title for t in templates),
    )
    return hydrated, full_names


def dispatch(today, recurring, cards, hub, *, task_config, state=None):
    from core.soma_dispatch import dispatch_life

    if state is None:
        raise ValueError("Soma task dispatch requires a durable journal")
    return dispatch_life(today, recurring, cards, hub, state, task_config)
