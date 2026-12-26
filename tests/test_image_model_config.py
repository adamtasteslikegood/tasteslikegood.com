"""KAN-581 keeps the hero model rollout scoped to development and staging."""

import pytest

from config import _resolve_image_model


@pytest.mark.parametrize(
    "environment", [None, "dev", "development", "staging", "production", "other"]
)
def test_hero_model_rollout(monkeypatch, environment):
    if environment is None:
        monkeypatch.delenv("FLASK_ENV", raising=False)
    else:
        monkeypatch.setenv("FLASK_ENV", environment)
    expected = (
        "gemini-nano-banana-2.1"
        if environment in {"production", "other"}
        else "gemini-nano-banana-3"
    )
    monkeypatch.delenv("GEMINI_IMAGE_MODEL", raising=False)
    assert _resolve_image_model() == expected
    monkeypatch.setenv("GEMINI_IMAGE_MODEL", "")
    assert _resolve_image_model() == expected
    monkeypatch.setenv("GEMINI_IMAGE_MODEL", "custom-model")
    assert _resolve_image_model() == "custom-model"
