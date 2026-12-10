import pytest
from pydantic import ValidationError

from core.config import Settings

BASE = {
    "soma_hub_url": "https://hub.example",
    "soma_hub_token": "synthetic",
    "soma_tasks_config": {},
}


def test_default_environment_binding():
    settings = Settings(**BASE)
    assert settings.soma_event_policy is None


def test_runtime_policy_selects_only_explicit_sources():
    settings = Settings(
        **BASE,
        soma_event_policy={
            "subscription_id": "sub",
            "tables": {"items": {"creation_defaults": {"priority": "Urgent"}}},
        },
    )
    assert settings.soma_event_policy["tables"]["items"]["creation_defaults"] == {
        "priority": "Urgent"
    }


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"subscription_id": "sub", "tables": {}},
        {"subscription_id": "sub", "tables": {"items": {"day_start_minutes": 1440}}},
    ],
)
def test_invalid_policy_fails_before_automation(policy):
    with pytest.raises(ValidationError):
        Settings(**BASE, soma_event_policy=policy)
