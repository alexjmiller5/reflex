"""Follow-up tasks for unpaid loans: overlay rows tagged Loan with `awaiting` set.

The task id derives from the overlay id, so a loan gets at most one reminder;
clearing `awaiting` (repayment) completes it if still open.
"""

import json
from datetime import date, timedelta

from core.soma_dispatch import _identity

LOAN_TAG = "Loan"
OVERDUE_DAYS = 90
CLOSED = {"Completed", "Canceled"}
TITLE_CHARS = 60


def task_id(overlay_id):
    return _identity("loan", overlay_id)


def _awaiting(row):
    tags = row.get("tags")
    if isinstance(tags, str):
        tags = json.loads(tags)
    text = row.get("awaiting")
    if row.get("deleted_at") or LOAN_TAG not in (tags or []) or not isinstance(text, str):
        return None
    return text.strip() or None


def dispatch_loans(hub, task_config, today):
    needed = {"title", "status", "lane", "due", "notes"}
    if task_config is None or not needed <= task_config["columns"].keys():
        return ["loan reminders: staged until a Tasks binding maps " + ", ".join(sorted(needed))]
    table, columns = task_config["table"], task_config["columns"]
    status = columns["status"]
    tasks = {r["id"]: r for r in hub.pull_rows(table, [status])}
    cutoff = today - timedelta(days=OVERDUE_DAYS)
    created = completed = 0
    for row in hub.pull_rows("overlay", ["source", "source_id", "tags", "awaiting"]):
        target = task_id(row["id"])
        task = tasks.get(target)
        awaiting = _awaiting(row)
        if awaiting is None:
            if task and not task.get("deleted_at") and task.get(status) not in CLOSED:
                completed += 1
                if not hub.dry_run:
                    live = hub.read_row(table, target, [status])
                    revision = {k: live[k] for k in ("updated_at", "hub_at")}
                    hub.patch_row(table, target, {status: "Completed"}, revision)
            continue
        if task:  # open or closed by hand: never a second reminder
            continue
        txns = [
            t
            for t in hub.pull_rows(
                f"txns_{row['source']}", ["date", "amount"], where={"id": row["source_id"]}
            )
            if not t.get("deleted_at")
        ]
        if not txns or date.fromisoformat(txns[0]["date"][:10]) >= cutoff:
            continue
        txn = txns[0]
        summary = awaiting.splitlines()[0]
        if len(summary) > TITLE_CHARS:
            summary = summary[: TITLE_CHARS - 3].rstrip() + "..."
        notes = (
            f"Awaiting: {awaiting}\n\nTransaction date: {txn['date']}\n"
            f"Amount: {txn['amount']}\nOverlay: {row['id']}"
        )
        values = {
            "title": f"Follow up on unpaid loan: {summary}",
            "status": "To Do",
            "lane": "Me",
            "due": today.isoformat(),
            "notes": notes,
        }
        created += 1
        if not hub.dry_run:
            hub.insert_rows(table, [{"id": target, **{columns[k]: v for k, v in values.items()}}])
    return [f"loan reminders: {created} created, {completed} completed"]
