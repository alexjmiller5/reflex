"""Unpaid loans older than 90 days get one follow-up task, closed when repaid."""

import copy
import json
from datetime import date

from core.loan_reminders import dispatch_loans, task_id

TODAY = date(2030, 6, 1)
TASKS = {
    "table": "work_items",
    "columns": {
        "title": "name",
        "due": "due_on",
        "status": "state",
        "notes": "body",
        "lane": "who",
    },
}


class Hub:
    dry_run = False

    def __init__(self, awaiting="Friend owes back 40 for concert tickets", day="2030-01-15"):
        self.patches = []
        self.tables = {
            "overlay": [
                {
                    "id": "bank:t1",
                    "source": "bank",
                    "source_id": "t1",
                    "tags": json.dumps(["Loan"]),
                    "awaiting": awaiting,
                },
                {"id": "bank:t2", "source": "bank", "source_id": "t2", "tags": None},
            ],
            "txns_bank": [
                {"id": "t1", "date": day, "amount": -40.0},
                {"id": "t2", "date": "2029-01-01", "amount": -5.0},
            ],
            "work_items": [],
        }

    def pull_rows(self, table, columns, *, where=None):
        return [
            {k: copy.deepcopy(v) for k, v in r.items() if k in {*columns, "id", "deleted_at"}}
            for r in self.tables[table]
            if all(r.get(k) == v for k, v in (where or {}).items())
        ]

    def read_row(self, table, row_id, columns):
        return next(
            {**r, "updated_at": "u", "hub_at": "h"} for r in self.tables[table] if r["id"] == row_id
        )

    def insert_rows(self, table, rows):
        self.tables[table].extend(copy.deepcopy(rows))

    def patch_row(self, table, row_id, values, expected_revision):
        assert expected_revision == {"updated_at": "u", "hub_at": "h"}
        self.patches.append(row_id)
        next(r for r in self.tables[table] if r["id"] == row_id).update(values)


def test_old_unpaid_loan_creates_one_task_and_completes_it_when_repaid():
    hub = Hub()
    dispatch_loans(hub, TASKS, TODAY)
    dispatch_loans(hub, TASKS, TODAY)
    [task] = hub.tables["work_items"]
    assert task["id"] == task_id("bank:t1")
    assert task["name"] == "Follow up on unpaid loan: Friend owes back 40 for concert tickets"
    assert task["state"] == "To Do" and task["who"] == "Me" and task["due_on"] == "2030-06-01"
    for part in ("Friend owes back 40 for concert tickets", "2030-01-15", "-40.0", "bank:t1"):
        assert part in task["body"]
    hub.tables["overlay"][0]["awaiting"] = None
    dispatch_loans(hub, TASKS, TODAY)
    dispatch_loans(hub, TASKS, TODAY)
    assert task_id("bank:t1") in hub.patches and len(hub.patches) == 1
    assert hub.tables["work_items"][0]["state"] == "Completed"


def test_recent_loan_waits_and_long_text_is_shortened():
    hub = Hub(day="2030-03-10")
    dispatch_loans(hub, TASKS, TODAY)
    assert hub.tables["work_items"] == []
    hub = Hub(awaiting="x" * 200 + "\nsecond line")
    dispatch_loans(hub, TASKS, TODAY)
    title = hub.tables["work_items"][0]["name"]
    assert len(title) < 100 and title.endswith("...")


def test_closed_task_is_not_recreated_or_reopened():
    hub = Hub()
    dispatch_loans(hub, TASKS, TODAY)
    hub.tables["work_items"][0]["state"] = "Canceled"
    dispatch_loans(hub, TASKS, TODAY)
    hub.tables["overlay"][0]["awaiting"] = ""
    dispatch_loans(hub, TASKS, TODAY)
    assert len(hub.tables["work_items"]) == 1 and hub.patches == []


def test_dry_run_writes_nothing():
    hub = Hub()
    hub.dry_run = True
    assert dispatch_loans(hub, TASKS, TODAY) == ["loan reminders: 1 created, 0 completed"]
    assert hub.tables["work_items"] == []


def test_binding_without_needed_columns_stays_staged():
    hub = Hub()
    [line] = dispatch_loans(hub, {"table": "work_items", "columns": {"title": "name"}}, TODAY)
    assert "staged" in line and hub.tables["work_items"] == []
