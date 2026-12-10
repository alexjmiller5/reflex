from dataclasses import replace
from datetime import date

import pytest

from core.dispatcher import _hydrate_recipients
from core.registry import RecurringSpec, TaskTemplate

RECIPIENTS = ("r1", "r2", "r3", "r4", "r5")
FAKE_PEOPLE = [
    {"id": pid, "name": f"Person{i} Surname", "deleted_at": None}
    for i, pid in enumerate(RECIPIENTS)
]


class FakeHub:
    def pull_rows(self, table, columns):
        assert table == "people"
        return FAKE_PEOPLE


CHRISTMAS = RecurringSpec(
    key="christmas",
    mode="fixed",
    interval_months=12,
    anchor=date(2026, 10, 15),
    match_titles=(),
    templates=(),
    gift_recipients=RECIPIENTS,
)


def test_hydration_builds_the_brainstorm_then_buy_pairs():
    spec, full_names = _hydrate_recipients(CHRISTMAS, FakeHub())
    assert len(spec.templates) == 10 and len(full_names) == 5
    buys = [t for t in spec.templates if t.blocked_by_prev]
    assert len(buys) == 5 and all(t.due_offset_days == 30 for t in buys)
    # first names only in task titles, full names for the Gifts page titles
    assert (
        spec.templates[0].title
        == "Brainstorm and come up with an idea for Person0's Christmas Gift"
    )
    assert full_names[RECIPIENTS[0]] == "Person0 Surname"
    assert spec.match_titles == tuple(t.title for t in spec.templates)


def test_hydration_names_the_recipient_id_missing_from_soma():
    # a gift_recipients id that no people row matches (wrong id format, a
    # hard-deleted person) used to surface as a bare KeyError that killed
    # the whole daily run - it has to say which id and which table to fix
    spec = replace(CHRISTMAS, gift_recipients=("r1", "nope"))
    with pytest.raises(RuntimeError, match="nope"):
        _hydrate_recipients(spec, FakeHub())


def test_gift_templates_preserve_recipient_specific_lanes_and_instructions():
    # Removing the recipient-keyed override would erase lane and research instructions.
    configured = replace(
        CHRISTMAS,
        templates=(
            TaskTemplate(
                key="r1:brainstorm",
                title="Research gift ideas for {name}",
                tags=("Gifts",),
                priority="High",
                lane="AI",
                notes="Recipient {name}, people.id={person_id}. Review messages and people notes.",
            ),
            TaskTemplate(
                key="r1:buy",
                title="Buy chosen gift",
                tags=("Gifts",),
                priority="High",
                lane="Me",
                due_offset_days=30,
                blocked_by_prev=True,
                notes="Recipient {name}, people.id={person_id}.",
            ),
        ),
    )
    hydrated, _ = _hydrate_recipients(configured, FakeHub())
    first, second = hydrated.templates[:2]
    assert first.lane == "AI" and second.lane == "Me"
    assert first.title == "Research gift ideas for Person0 Surname"
    assert first.notes == (
        "Recipient Person0 Surname, people.id=r1. Review messages and people notes."
    )
    assert second.notes == "Recipient Person0 Surname, people.id=r1."
    assert second.blocked_by_prev and second.due_offset_days == 30
    assert first.key == "r1:brainstorm" and second.key == "r1:buy"
    assert hydrated.templates[2].key == "r2:brainstorm"  # unconfigured recipient fallback
