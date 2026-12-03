# reflex

All of Alex's native Notion automations, codified as code and deployed on
[Modal](https://modal.com): a daily cron dispatcher (recurring tasks,
compliance reconciler) plus a Notion webhook receiver (event-triggered
rules). No Dockerfile, no Terraform - all infrastructure lives in `app.py`
as code.

## Layout

```
app.py                 Modal shim - image, secrets, endpoints, schedule
src/core/               business logic (plain Python, portable)
src/core/registry.py   Notion ids + spec model/loaders (spec DATA lives in soma)
src/core/notion.py     Notion API client
src/core/hub.py        soma hub client - pulls the spec tables at run time
scripts/run_local.py   dry-run the dispatch logic with no Modal at all
tests/                  pytest
.env.tpl                secrets manifest (1Password op:// refs, committed)
justfile                dev / test / run / sync-secrets / deploy
```

See `AGENTS.md` for the architecture rule and stack.

## Event rules

Task defaults (due date, tag and priority) apply only at creation. Completion,
review and remedy timestamps react only to changes to their corresponding
status or checkbox, using the event's timestamp. Editing a title, note or
date does not infer when a historical task was completed. Existing nonempty
dates are preserved, and reopening a task clears its completion date.

The daily sweep reports contradictory dates (for example, an open task with
a completion date). Unknown historical dates stay blank without generating
backfill tasks.

## Bootstrap (one-time, manual)

1. `op-project-bootstrap .env.tpl --repo alexjmiller5/reflex` -
   creates the `Reflex` vault, the `Reflex ENV` item
   (one field per `.env.tpl` line), AND the `Reflex CI Modal Token` deploy-token item (bootstrap
   scans `.github/workflows/*.yml` for `op://` refs and mints a dedicated
   token pair via `scripts/provision.py` and Modal's browser approval flow;
   no plaintext credentials touch disk), plus the read-only
   `reflex-ci` service account and the repo's
   `OP_SERVICE_ACCOUNT_TOKEN` GitHub secret.
   (Local `just dev` / `just run` need no `~/.modal.toml` either - the
   machine-wide `modal` wrapper injects the same 1P-held token.)
2. For a Notion-backed deployment only, supply `NOTION_API_TOKEN` and optional
   `NOTION_WEBHOOK_SECRET` through the server's secret delivery, then create
   the webhook subscription (Notion has no API for this - integration
   settings only):
   - Deploy first (push to `main`) so `notion_webhook`'s URL exists.
   - **Re-subscribing later** (new endpoint URL, new integration): clear
     `NOTION_WEBHOOK_SECRET` first and redeploy. Notion posts the handshake
     token unsigned, so the endpoint only accepts a handshake while no
     secret is set - otherwise anyone could spray fake tokens into the logs
     and have one adopted as the signing secret. A 401 on the handshake
     means the old secret is still configured.
   - `notion.so/profile/integrations` -> the integration -> **Webhooks**
     tab -> paste the deployed endpoint URL -> subscribe to
     `page.created` and `page.properties_updated`.
   - Notion POSTs a one-time verification payload to the endpoint; it's
     logged (`just logs`) and also shown directly in the integration UI -
     copy the token either place.
   - Update the project's ENV item by its stable vault/item IDs, preserving
     all existing tags: `op-personal item edit <env-item-id> --vault <vault-id>
     --tags "<existing-tags>" "NOTION_WEBHOOK_SECRET=<token>"`.
   - `just sync-secrets` to push it to the deployed Modal secret, then
     make a small test edit on any watched DB and confirm `just logs`
     shows the event handled (not a 401).

## Local runs

The default deployment manifest selects Soma. A Soma task binding and explicit
retirement of every Notion event source allow `NOTION_API_TOKEN` to be absent.
Any still-selected Notion backend requires that credential before startup.
Without it, the Notion webhook acknowledges delivery without parsing or acting
on the payload. Retired source IDs remain runtime configuration.

- `just run-local` - dry run: same dispatch logic with zero Modal involvement,
  `DRY_RUN=true` forced so nothing writes to Notion (`scripts/run_local.py`).
- `just run` - **not a dry run** - triggers `daily()` once against real Modal
  infra (ephemeral container, not the deployed schedule) and performs real
  writes to Notion.

## Soma workflow events

The scheduled `daily` function is a serialized ten-minute tick. Recurring dispatch
and the remaining Notion compliance sweep still become due at 11:30 UTC and run
once per due day. Failed ticks do not advance the durable success marker. A
hub GET that receives HTTP 500/502/503/504 retries twice after 1 and 2 seconds;
exhaustion still fails the tick. Writes use journal recovery instead of HTTP
response retries, since their outcome may already be committed. A
burst of event work that a drain cannot finish is retained, not a failure: daily
work waits for a settled drain and the wake listener keeps draining. The tick
fails, and Modal alerts, only once event work has stayed pending for 30 minutes. The
existing schedule slot is reused. Between ticks Reflex listens on the hub's wake
socket and drains the subscription when a commit touches a watched table, so
events apply within seconds while a quiet hour costs about two dozen hub
requests. Daily reads come from an incrementally pulled copy of each table on
the volume (`/state/tables.json`); deleting that file only costs one full pull.

`SOMA_EVENT_POLICY` is optional JSON runtime configuration containing a
`subscription_id` and `tables` object. Each table policy names its columns,
transition values, creation defaults, timezone and optional day boundary.
A `creation_outcome.when` condition matches a scalar exactly or any value in
an array; all named conditions must match. This supports several accepted
categories while still requiring successful execution. No
policy means no Soma event writes. `NOTION_RETIRED_SOURCES` is an explicit
comma-separated list of migrated Notion data source IDs; it disables their old
webhook rules and compliance sweeps without disabling unrelated sources.

The subscription must advertise `durable-pull-v1` and `scalar-lifecycle-v1`, watch
exactly the configured policy columns, and enable `lifecycle: true` for every
source. The caller needs only the selected table reads/writes and the exact
subscription consume grant. Conditional effects require `revision-v1`.

Reflex owns the `reflex-events` Modal Volume. Its journal stores the watched
projection, pending effects, delivery receipts and daily success marker. Each
assignment commits to the volume before delivery acknowledgment. Only the
serialized `daily` function writes this journal. Do not mount it into another
writer or run overlapping deployment versions. Pause event execution and drain
the old invocation before replacing an active consumer deployment; resume after
the new version has loaded the same checkpoint. Local file locking protects
same-container invocations, not distributed writers.

Before activation, reconcile a frozen baseline against the subscription cursor.
Do not use an ordinary paginated scan as a frozen snapshot. Keep the resulting
JSON outside the repository:

```json
{"through_seq":"0","tables":{"records":[{"id":"record-1","state":"Open","finished":null,"deleted_at":null}]}}
```

Install it through the supported serialized operator entrypoint:

```sh
modal run app.py --seed-file /path/to/private-baseline.json
```

The entrypoint calls the deployed worker and refuses an existing seed or a
checkpoint different from the hub's acknowledged cursor. Policy changes normally
require deliberate reconciliation and a new subscription. Creation-only rule
changes that keep the watched columns can use the serialized
`modal run app.py::adopt_creation_rules --previous-policy-file <private-policy.json>`
entrypoint after deployment: it drains using the exact previous policy, verifies
the checkpoint and absence of pending effects, and carries the existing projection
forward without reapplying defaults to historical rows. Column changes still
require a new subscription except for a column rename the
subscription followed (Soma renames a selected column once the subscription is
drained): deploy the policy with the new names, then run
`modal run app.py::adopt_renames --renames '{"<table>": {"<old>": "<new>"}}'`.
The serialized worker moves the journal's observed values and pending effects
to the new names, and refuses unless the subscription's sources equal the new
policy and the renames explain every watched column. Until then each drain
fails closed on the source mismatch. Seeding does not infer completion dates or apply
creation defaults to historical rows. `DRY_RUN` never persists consumer state,
acknowledges deliveries, patches rows or advances daily success; a preview that
cannot read beyond the outstanding batch is explicitly incomplete.

Retries fold actual event order and retain manual date edits. Deletes discard
queued effects; restores are not new creations. Before each conditional patch,
the consumer reads the live row, drains through a subsequently captured
subscription high-water mark, then uses both row revision fields. Lost replies
are resolved by replaying subscription events rather than resending an
unconditional write.

### Recurring task writer

`SOMA_TASKS_CONFIG` independently selects the Soma task adapter. It contains
`table`, `time_zone`, semantic-to-catalog `columns` (title, status, due, completed,
tags, priority, notes, links, blocked_by, and optional lane/dispatch), creation `defaults`,
optional `day_start_minutes` (0 through 1439, default 0) and optional `adoptions`.
Due and completed values may be dates, UTC instants or floating local times
(`YYYY-MM-DDTHH:MM`); a timed value counts on its logical day, the date of that
local time minus `day_start_minutes`. Recurring tasks are always created date-only.
Each recurring template has a stable `key` separate from its title, and may name a
`lane` (who does the task); a template with a lane needs the lane column binding
and fails closed without it. If the binding also maps `dispatch`, new AI-lane
tasks carry `Requested` for the independent Agent Dispatch consumer. Other lanes
keep their configured defaults. Retries retain the original occurrence and never
reset an existing task's dispatch state.
An adoption names `spec_key`, `occurrence` (date label), `template_key` and
`target_id`. Accepted mappings are retained in the journal even when no new task
is due. Removing configuration cannot erase or rebind them; a missing adopted
target fails closed, and a tombstoned target remains handled.

The writer saves the entire occurrence before its first insert, including IDs,
field values and dependency links. Recovery completes that saved intent before
planning later occurrences. Existing identities are never overwritten. Gift
bindings add their own table/columns, defaults, description/date templates and
optional task links to the same retained occurrence. Failed gift creation is
recoverable even after all related tasks were created.

Gift specs may supply recipient-keyed templates (`<people-id>:brainstorm` and
`<people-id>:buy`) in `templates` to set lanes, instructions and other task values.
In configured titles and notes, `{name}` resolves to the recipient's full name;
`{person_id}` in notes resolves to their stable Soma people ID. Unconfigured
recipients retain the built-in task pair.

Card keepalive tasks use the selected Soma binding and `keepalive_defaults`
(tags, priority and optional lane);
each card's occurrence identity is its `account_id`. An absent task binding
preserves the existing Notion writer.

## Preference sources

`SOMA_PREFERENCES_SOURCE=env` is the default. It reads the existing task and
season environment settings. With `soma`, Reflex reads both live preference
records from `reflex_preferences` before opening the automation journal.
`task-binding` carries the task binding and `season-reminders` explicitly
enables or disables the season binding. Both records use envelope version 1.

Use `modal run app.py::verify_preferences` against the deployed comparison
entry point while normal scheduled runs continue with `env`. The command
returns two match flags and leaves the journal unopened. A process explicitly
configured with `verify` compares and exits. Invalid or unavailable records
stop a Soma-selected run. Preserve the environment bindings during rollout
so switching back to `env` reuses the existing journal and cursor.

## Season-completion reminders

`SOMA_SEASON_REMINDERS_CONFIG` optionally adds prospective reminders to the
existing daily dispatch. It acts only once `SOMA_TASKS_CONFIG` selects the Soma
Data Tasks binding; until then the daily run logs that it is staged and reads
nothing. Supply these runtime bindings:

- `shows`: `table`, `title_column`.
- `episodes`: `table`, `show_column`, `season_column`, `number_column`,
  `air_date_column`, `status_column`, `finished_value`.
- `title_prefixes`: selected show title prefixes, matched ignoring case.
- `title_template`: template with `{title}` and `{season}` placeholders.
- `task_values`: initial values keyed by actual task column names. These cannot
  override identity, title or due date; task bindings supply the latter columns.

A positive season is finished when it has episodes 1 through n with no gaps and
every one of them is live, has aired (air date on or before today) and is
watched. An announced or unscheduled episode holds the reminder, so a season
released in weekly batches does not fire after its first batch. Specials
(season 0) are excluded.
The initial scan retains already-completed seasons without creating reminders;
review that baseline before activation. Later completions create one stable
occurrence per show ID and season. Frozen intent survives ambiguous responses,
and existing tasks, including completed or deleted ones, remain unchanged.
Previously observed episode IDs remain required even if a later scan omits them.
All inventories must finish successfully before a journal update or task insert.

## Completion reminders

Set the service-side binding `SOMA_COMPLETION_RULES_TABLE` to a cataloged Soma
table with `id`, `config` (JSON), and ordinary lifecycle columns. Leave it empty
to disable this feature. Each live rule's config contains:

- `source_table`, `title_column`, `status_column`, `finished_value`.
- `title_template`, with a `{title}` placeholder.
- `task_values`, keyed by actual destination task columns (for example initial
  status, priority, lane and notes). It cannot override identity, lifecycle,
  generated title or due date.

`SOMA_TASKS_CONFIG` selects the destination table and its title/due columns.
Without it, rules stay staged. The service needs read grants for the rules,
source and destination columns, plus its existing insert-only task capability.
Keep configuration and reminder wording in runtime rows, editable through Soma,
rather than in this repository or client machine configuration.

The existing daily run scans the configured sources. Each rule's initial scan
records already-finished rows without creating reminders. Subsequent scans create
at most one task per stable source ID; reopening and finishing the same source
does not create another. New rules establish independent baselines. This is a
daily observation, not an exact transition stream: completions first observed
after the baseline are eligible, including newly added finished rows. Historical
imports should occur before activation; an intermediate finish-and-reopen between
scans is not observed.

Plans freeze before insert-only delivery. Retries preserve user edits, completed
tasks and tombstones. Disabling or removing a rule stops new plans but allows an
interrupted delivery to finish. A changed source binding requires a new rule ID.
Dry runs save neither baselines nor tasks. First activation requires reviewing the
source inventory, then verifying the initial journal baseline before claiming
the automation active. Never mark a real source finished merely to test delivery.

Operator inspection and initial baseline use the **existing deployed worker**,
including its single-container limit, volume reload and journal lock:

```sh
modal run app.py::completion_reminders --action status
modal run app.py::completion_reminders --action baseline
```

These entrypoints call the deployed function by name. They do not create another
journal writer or run the recurring/compliance sweep. Baseline initialization
requires non-dry-run settings and refuses if completion state already exists.
Use status afterward to read baseline, planned and pending counts without writes.
