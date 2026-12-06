"""#95: a tuning default ships only with a measured win. Offline; no provider calls."""


from app.core import local_model_settings
from scripts.tuning_gate import load_ledger


def test_local_presets_are_opt_ins_with_sources_and_no_hidden_defaults():
    opt_in = {e["id"].removeprefix("local.") for e in load_ledger()["opt_in"]}
    assert set(local_model_settings._PRESETS) == opt_in
    row = {"provider_type": "custom", "api_dialect": "openai",
           "models_json": [{"id": "plain"}, {"id": "declared", "local_settings": {"server": "vllm"}}]}
    # Neither an untuned model nor a bare server declaration sends anything.
    assert local_model_settings.local_request_extra(row, "plain") == {}
    assert local_model_settings.local_request_extra(row, "declared") == {}
