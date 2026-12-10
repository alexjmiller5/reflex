"""The actual deployment manifest delivers configured and disabled adapters."""

import json
import runpy
from pathlib import Path

from core.config import Settings
from core.handlers import EVENT_DBS


def test_deployment_manifest_preserves_optional_workflow_settings(monkeypatch):
    runtime = {
        "NOTION_API_TOKEN": "fixture",
        "NOTION_WEBHOOK_SECRET": "",
        "SOMA_HUB_URL": "https://example.invalid",
        "SOMA_HUB_TOKEN": "fixture",
        "NOTION_TASKS_PLACE_TAGS": "",
        "SOMA_EVENT_POLICY": json.dumps(
            {
                "subscription_id": "fixture",
                "tables": {"work_items": {"creation_defaults": {"priority": "High"}}},
            }
        ),
        "SOMA_PREFERENCES_SOURCE": "soma",
        "SOMA_TASKS_CONFIG": json.dumps({"table": "work_items"}),
        "SOMA_SEASON_REMINDERS_CONFIG": "null",
        "SOMA_COMPLETION_RULES_TABLE": "fixture_rules",
        "DAILY_HEALTHCHECK_URL": "https://heartbeat.example.invalid/reflex",
        "NOTION_RETIRED_SOURCES": ",".join(sorted(EVENT_DBS)),
    }
    # Simulate injection at the owning ENV boundary, then use the real deployed parser.
    rendered = []
    for line in Path(".env.tpl").read_text().splitlines():
        if line and not line.startswith("#"):
            key, reference = line.split("=", 1)
            rendered.append(key + "=" + runtime[key])
    env = runpy.run_path("scripts/sync_secrets.py")["parse_dotenv"]("\n".join(rendered))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("NOTION_API_TOKEN", raising=False)
    settings = Settings(_env_file=None)
    assert settings.soma_preferences_source == "soma"
    assert settings.soma_tasks_config == {"table": "work_items"}
    assert settings.soma_event_policy["subscription_id"] == "fixture"
    assert set(settings.retired_notion_sources) == EVENT_DBS
    assert settings.soma_season_reminders_config is None
    assert settings.soma_completion_rules_table == "fixture_rules"
    assert settings.daily_healthcheck_url.get_secret_value() == runtime["DAILY_HEALTHCHECK_URL"]
