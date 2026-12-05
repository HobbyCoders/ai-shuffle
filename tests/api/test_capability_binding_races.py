"""Catalog responses are observations of one DB revision, never another account."""

import pytest

from app.api import model_providers as api
from app.db import database as db


@pytest.fixture(autouse=True)
def clean_refresh_state():
    api._capability_locks.clear()
    api._capability_results.clear()
    yield
    api._capability_locks.clear()
    api._capability_results.clear()


def make_provider():
    return db.create_model_provider("catalog-race", "Catalog", "custom", "https://old.invalid",
                                    models=[{"id": "shared-model"}])


def models(level):
    return [{"id": "shared-model", "reasoning_capabilities": {
        "version": 1, "effort_levels": [level], "default_effort": level,
    }}]


async def test_conditional_write_rejects_edit_after_final_read(mock_db, monkeypatch):
    make_provider()

    async def fetch(*args, **kwargs):
        return api.FetchModelsResponse(source="upstream", models=models("high"))

    original_update = db.update_model_provider

    def race(provider_id, **kwargs):
        original_update(provider_id, models_json=models("low"))
        return original_update(provider_id, **kwargs)

    monkeypatch.setattr(api, "_fetch_models", fetch)
    monkeypatch.setattr(db, "update_model_provider", race)
    assert await api._refresh_provider_capabilities("catalog-race") is False
    assert db.get_model_provider("catalog-race")["models_json"][0]["reasoning_capabilities"]["effort_levels"] == ["low"]
