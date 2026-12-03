"""soma hub client - the only module besides notion.py that does network I/O.

Pulls the automation catalog rows (recurring specs, keepalive cards) and the
people names the Christmas generator needs; pushes the gift rows it creates.
Opens the hub's wake socket for the subscription consumer.
"""

from datetime import datetime, timezone
import time

import httpx
from urllib.parse import quote

from core import table_pull


class HubClient:
    def __init__(self, url: str, token: str, dry_run: bool = False):
        self.url, self.token, self.dry_run = url.rstrip("/"), token, dry_run
        self.requests = 0  # logged per run, so request volume stays visible

    def _request(self, method, path, **kwargs):
        self.requests += 1
        # Retry only connection establishment, before any request is sent.
        # A lost response to a write must still reach the journal's recovery path.
        with httpx.Client(transport=httpx.HTTPTransport(retries=2)) as client:
            resp = client.request(
                method,
                f"{self.url}{path}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=30,
                **kwargs,
            )
        resp.raise_for_status()
        return resp.json()

    def _post(self, path, body):
        if path in {"/v1/rows/pull", "/v1/cursor"}:
            return self._read("POST", path, json=body)
        return self._request("POST", path, json=body)

    def _get(self, path):
        return self._read("GET", path)

    def _read(self, method, path, **kwargs):
        for attempt in range(3):
            try:
                return self._request(method, path, **kwargs)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status not in {500, 502, 503, 504} or attempt == 2:
                    raise
                delay = 2**attempt
                print(f"hub {method} {path}: HTTP {status}; retry in {delay}s")
                time.sleep(delay)

    def changes_socket(self):
        """The hub's wake socket: one `{seq, tables}` text message per burst of
        commits. Keepalive pings (answered at the edge) detect a dead socket."""
        from websockets.sync.client import connect

        return connect(
            "ws" + self.url.removeprefix("http") + "/v1/changes",
            additional_headers={"Authorization": f"Bearer {self.token}"},
            subprotocols=["soma-changes-v1"],
            user_agent_header="reflex",
            open_timeout=30,
        )

    def pull_tables(self, tables, state):
        """soma's incremental table pull (`table_pull.py`) over this client."""
        return table_pull.pull_tables(self.url, self.token, tables, state, post=self._post)

    def session(self):
        return self._get("/v1/session")

    def subscription_status(self, subscription_id):
        return self._get(f"/v1/subscriptions/{quote(subscription_id, safe='')}")

    def poll_events(self, subscription_id):
        return self._get(f"/v1/subscriptions/{quote(subscription_id, safe='')}/events?wait=0")

    def acknowledge(self, subscription_id, delivery_id):
        if self.dry_run:
            return None
        return self._post(
            f"/v1/subscriptions/{quote(subscription_id, safe='')}/ack",
            {"delivery_id": delivery_id},
        )

    def read_row(self, table, row_id, columns):
        rows = self.pull_rows(table, columns, where={"id": row_id})
        if len(rows) > 1 or (rows and rows[0].get("id") != row_id):
            raise RuntimeError("hub returned an ambiguous row identity")
        return rows[0] if rows else None

    def pull_rows(self, table: str, columns, *, since="", where=None) -> list[dict]:
        """Exhaust bounded pages, including tombstones; a failed page raises.

        This is a scan, not a frozen snapshot. Consumers choose whether to
        filter tombstones and must reconcile writes made during the scan.
        """
        body = {"table": table, "columns": list(columns), "since": since, "limit": 200}
        if where is not None:
            body["where"] = where
        rows, seen = [], set()
        while True:
            page = self._post("/v1/rows/pull", body)
            if "next_cursor" not in page:
                raise RuntimeError("hub omitted the pagination cursor")
            rows.extend(page["rows"])
            cursor = page["next_cursor"]
            if cursor is None:
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise RuntimeError("hub returned an invalid or repeated cursor")
            seen.add(cursor)
            body["after"] = cursor

    def workflow_preferences(self) -> list[dict]:
        page = self._post(
            "/v1/rows/pull",
            {
                "table": "reflex_preferences",
                "columns": ["id", "kind", "config", "deleted_at"],
                "limit": 3,
            },
        )
        if page["next_cursor"] is not None or not isinstance(page["rows"], list):
            raise ValueError("invalid Reflex preferences page")
        return page["rows"]

    def insert_rows(self, table: str, rows: list[dict]) -> dict | None:
        """Create stable identities without overwriting an existing row.

        A retry must reuse the same IDs. Partial rejection or an incomplete
        receipt raises; HTTP success alone does not prove batch success.
        Dry-run returns no committed receipt.
        """
        if self.dry_run:
            print(f"DRY RUN insert {len(rows)} rows into {table}")
            return None
        # The hub requires an edit timestamp on every inserted row; stamp it at
        # send time so a retried frozen plan never carries a stale one.
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        rows = [{"updated_at": now, **row} for row in rows]
        columns = sorted({k for row in rows for k in row})
        out = self._post("/v1/rows/insert", {"table": table, "columns": columns, "rows": rows})
        if not all(isinstance(out.get(key), list) for key in ("inserted", "existing", "rejected")):
            raise RuntimeError("hub returned an invalid insert receipt")
        if out["rejected"]:
            # Rejections name id/col/rule and catalog terms, never free-text values.
            raise RuntimeError(
                f"hub rejected {len(out['rejected'])} rows from {table}: {out['rejected']}"
            )
        accepted = out["inserted"] + out["existing"]
        expected = [row["id"] for row in rows]
        if (
            len(accepted) != len(expected)
            or len(set(accepted)) != len(accepted)
            or set(accepted) != set(expected)
        ):
            raise RuntimeError("hub returned an incomplete or ambiguous insert receipt")
        return out

    def patch_row(
        self, table: str, row_id: str, values: dict, expected_revision: dict
    ) -> dict | None:
        """Conditionally edit one live row; never fall back to an upsert.

        On conflict the caller must reread and recompute its effect before
        trying again. Dry-run returns no committed receipt.
        """
        if self.dry_run:
            print(f"DRY RUN patch {table}/{row_id}: {sorted(values)}")
            return None
        receipt = self._post(
            "/v1/rows/patch",
            {
                "table": table,
                "id": row_id,
                "values": values,
                "expected_revision": expected_revision,
            },
        )
        revision = receipt.get("revision")
        if (
            receipt.get("id") != row_id
            or not isinstance(revision, dict)
            or not isinstance(revision.get("updated_at"), str)
            or not isinstance(revision.get("hub_at"), str)
        ):
            raise RuntimeError("hub returned an invalid patch receipt")
        return receipt

    def push_rows(self, table: str, rows: list[dict]) -> dict:
        """Upsert rows; the hub validates them against the catalog and returns
        {"upserted", "rejected": [...]}. A rejection is surfaced, never retried."""
        if self.dry_run:
            print(f"DRY RUN push {table}: {rows}")
            return {"upserted": 0, "rejected": []}
        columns = sorted({k for r in rows for k in r})
        return self._post("/v1/rows/push", {"table": table, "columns": columns, "rows": rows})
