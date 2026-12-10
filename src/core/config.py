"""Settings from env vars - Modal Secret in the cloud, `op run` locally.

One field per line in .env.tpl. Instantiate Settings() inside functions,
not at import time, so tests can run without secrets.
"""

from datetime import datetime, timezone
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings

from core.soma_events import _columns
from core.rules import evaluate_transition


class Settings(BaseSettings):
    soma_hub_url: str  # soma hub serving the recurring_specs/cc_keepalive_cards tables
    soma_hub_token: str
    dry_run: bool = False
    daily_healthcheck_url: SecretStr = SecretStr("")
    soma_event_policy: dict | None = None
    soma_preferences_source: Literal["env", "verify", "soma"] = "env"
    soma_tasks_config: dict | None = None
    soma_season_reminders_config: dict | None = None
    soma_completion_rules_table: str = ""

    @model_validator(mode="after")
    def validate_selected_backends(self):
        if self.soma_preferences_source == "env" and self.soma_tasks_config is None:
            raise ValueError("Soma task dispatch requires a task binding")
        return self

    @field_validator("soma_event_policy")
    @classmethod
    def validate_event_policy(cls, policy):
        if policy is None:
            return None
        try:
            if not isinstance(policy["subscription_id"], str) or not policy["subscription_id"]:
                raise ValueError("subscription_id is required")
            if not isinstance(policy["tables"], dict) or not policy["tables"]:
                raise ValueError("tables must contain runtime policies")
            for table, rules in policy["tables"].items():
                if not isinstance(table, str) or not table or not isinstance(rules, dict):
                    raise ValueError("invalid table policy")
                columns = _columns(rules)
                if not columns or any(not isinstance(c, str) or not c for c in columns):
                    raise ValueError("policy must watch named columns")
                if set(columns) & {"id", "updated_at", "hub_at", "deleted_at"}:
                    raise ValueError("policy cannot modify identity or lifecycle columns")
                evaluate_transition({}, {}, set(), datetime.now(timezone.utc), rules)
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid event policy structure") from exc
        return policy
