from core.config import Settings


def test_soma_runs_without_legacy_retirement_settings():
    settings = Settings(
        soma_hub_url="https://example.invalid",
        soma_hub_token="synthetic",
        soma_preferences_source="soma",
    )
    assert settings.soma_preferences_source == "soma"
    assert not any(name.startswith("notion_") for name in type(settings).model_fields)
