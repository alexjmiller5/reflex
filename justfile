set shell := ["bash", "-cu"]

default:
    @just --list

# Dev: live-reloading deploy of app.py against real Modal infra
dev:
    modal serve app.py

test:
    uv run pytest

# All static analysis (read-only, CI-safe)
check:
    uv run ruff check . && uv run ruff format --check .

fmt:
    uv run ruff format . && uv run ruff check --fix .

# Stream logs from the deployed app
logs:
    modal app logs reflex

# Push .env.tpl secrets into the Modal secret store (no plaintext touches disk;
# the modal CLI rejects process-substitution FIFOs, hence the stdin script).
# The Modal SDK uses the caller's MODAL_TOKEN_ID and MODAL_TOKEN_SECRET,
# or the caller's configured Modal profile.
sync-secrets:
    op inject -i .env.tpl | uv run scripts/sync_secrets.py reflex

deploy: test sync-secrets
    modal deploy app.py

# --- project-specific recipes below (one-offs live in scripts/, run directly) ---

# Trigger daily() once against real Modal infra (not deployed - runs in a temp container)
run:
    op run --env-file=.env.tpl -- modal run app.py::daily --manual

# Same dispatch logic, no Modal at all - forced DRY_RUN so nothing writes to Notion
# (PYTHONPATH=src: plain `uv run` doesn't apply pytest's pythonpath config,
# and Modal's add_local_dir only wires up `core` in the deployed container)
run-local:
    PYTHONPATH=src DRY_RUN=true op run --env-file=.env.tpl -- uv run scripts/run_local.py
