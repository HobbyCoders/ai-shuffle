"""Production source adapters with fake credentials, schema and provider I/O."""
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.generation_resolver import (
    Candidate,
    INCLUDED_PRICE,
    Resolver,
    RunContext,
    UNKNOWN_PRICE,
    DO_NOT_RETRY,
)
from app.services.generation_sources import Sources
from app.services.fal_schema import ModelSchema, ParamField

CONTEXT = RunContext(session_id="session", unattended=False, owner=True)


@pytest.mark.parametrize("source,account,model,size,quality,fmt", [
    ("openai", "api-a", "test-image", "1024x1024", "low", "png"),
    ("xai", "api-b", "test-imagine", "1k", None, "jpeg"),
])
async def test_verified_api_table_drives_catalog_settings_pricing_and_submission(
    backend: Sources, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    source: str, account: str, model: str, size: str, quality: str | None, fmt: str,
) -> None:
    import base64
    from app.core import (
        artifact_store,
        native_image_verification as verification,
        native_generation_settings as native,
    )
    from app.core.provider import api_images
    from app.db import database
    from tests.core.test_native_image_tool import png

    record = verification.Verification(model, size, quality, fmt, "0.02", "mock probe only", "5")
    monkeypatch.setitem(verification.VERIFIED_API_IMAGES, source, record)
    row = {"id": account, "provider_type": source, "auth_mode": "api_key", "enabled": True,
           "base_url": verification.ENDPOINTS[source].rsplit("/images/", 1)[0],
           "auth_token": "fake-api-key"}
    monkeypatch.setattr(database, "get_model_provider", lambda *a, **kw: row)
    entry = (await backend.local_catalog("image", source=account, prompt="tree"))[0]
    assert entry.verified and entry.available and entry.price == record.price("tree")
    assert native.load(account).image.model_dump() == record.settings()
    calls = []

    def send(request: httpx.Request) -> httpx.Response:
        import json
        calls.append(json.loads(request.content))
        assert str(request.url) == verification.ENDPOINTS[source]
        assert request.headers["Authorization"] == "Bearer fake-api-key"
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})

    monkeypatch.setattr(
        api_images, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(send)),
    )
    monkeypatch.setattr(backend, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(artifact_store, "ARTIFACTS_DIR", tmp_path / "artifacts")
    output = await Resolver(backend).generate(
        "image", {"prompt": "tree", "source": account}, CONTEXT,
    )
    assert output["status"] == "completed" and output["price"] == record.price("tree")
    assert len(calls) == 1 and calls[0]["model"] == model and calls[0]["n"] == 1
    # No unverified option can reach transport, and explicit disabling wins.
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": account,
                                                       "options": {"size": "unverified"}}, CONTEXT)
    assert output["status"] == "refused" and len(calls) == 1
    native.save(account, native.NativeGenerationSettings(image=None, video=None))
    output = await Resolver(backend).generate(
        "image", {"prompt": "tree", "source": account}, CONTEXT,
    )
    assert output["status"] == "refused" and len(calls) == 1


async def test_api_images_unverified_never_reads_credentials_or_opens_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import native_generation_settings as native, native_image_verification as verification
    from app.core.provider import api_images
    from app.db import database

    def forbidden(*a: Any, **kw: Any) -> NoReturn:
        pytest.fail("No credential/transport access is allowed without verification")

    monkeypatch.setattr(database, "get_model_provider", forbidden)
    monkeypatch.setattr(api_images, "http_client", forbidden)
    unverified = native.NativeImageSettings(model="unverified", size="auto", quality="auto", format="png")
    # With the reviewed records, an unrecorded combination is refused before
    # any credential read; with no record, the provider is not verified at all.
    for source in ("openai", "xai"):
        items, warning = await api_images.generate("api", source, "tree", unverified)
        assert items == [] and warning and "No retry" in warning
    monkeypatch.setattr(verification, "VERIFIED_API_IMAGES", {})
    for source in ("openai", "xai"):
        items, warning = await api_images.generate("api", source, "tree", unverified)
        assert items == [] and "not yet verified" in warning

PRICE = {"currency": "USD", "unit": "item", "amount": "0.05", "total": "0.05", "status": "estimated"}


@pytest.fixture
def backend(monkeypatch):
    from app.services.fal_catalog import CatalogModel, catalog_service
    from app.services.fal_schema import schema_service
    from app.db import model_providers
    from app.network import runners
    from app.core import fal_credential

    node = SimpleNamespace(submit=AsyncMock(return_value={"result": {"success": True, "output_url": "/fake-image"}}))
    source = Sources(node, CONTEXT, local_only=True)
    monkeypatch.setattr(runners, "self_device_id", lambda: "worker-a")
    monkeypatch.setattr(fal_credential, "api_key", lambda user=None: "test-fal-key")
    monkeypatch.setattr(catalog_service, "ensure", AsyncMock())
    # One text model of whichever kind is searched (discovery filters by operation).
    monkeypatch.setattr(catalog_service, "search", lambda **kw: [CatalogModel(
        "fake/model", "Fake", f"text-to-{kw.get('output_type') or 'image'}", "")])
    monkeypatch.setattr(catalog_service, "find", AsyncMock(side_effect=lambda model, key: (
        CatalogModel(model, "Fake", "", "") if model == "fake/model" else None)))
    schema = ModelSchema("fake/model", [ParamField("prompt", is_primary_text=True, required=True),
        ParamField("num_images", type="integer", default=1, minimum=1, maximum=4),
        ParamField("size", type="enum", default="square", enum=["square", "wide"])], "prompt")
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    from app.db import database
    rows = [{"id": "plan-a", "provider_type": "chatgpt", "auth_token": "never-return-this"},
            {"id": "plan-b", "provider_type": "grok"}, {"id": "api-a", "provider_type": "openai", "auth_mode": "api_key"},
            {"id": "api-b", "provider_type": "xai", "auth_mode": "api_key"}]
    monkeypatch.setattr(model_providers, "list_usable_model_providers", lambda: rows)
    # Stored Native generation settings are read through the real load() and
    # the isolated test DB; only the provider rows are fixtures.
    monkeypatch.setattr(database, "get_model_provider", lambda provider_id, include_token=True: next(
        ({k: v for k, v in r.items() if k != "auth_token"} for r in rows if r["id"] == provider_id), None))
    monkeypatch.setattr(source, "fal_price", AsyncMock(return_value=dict(PRICE)))
    return source


async def test_catalog_does_not_serialize_credentials_and_uses_verified_table(backend, monkeypatch):
    from app.core import native_image_verification as verification
    entries = await backend.local_catalog("image")
    assert {e.source for e in entries} == {"fal", "chatgpt", "supergrok", "openai", "xai"}
    assert "never-return-this" not in repr([e.view() for e in entries])
    chatgpt = next(e for e in entries if e.source == "chatgpt")
    assert chatgpt.options == {"size": "auto", "quality": "auto", "format": "png"}
    assert chatgpt.verified
    # Plan images have no per-item charge: a known zero, never an unknown price.
    assert chatgpt.price == INCLUDED_PRICE
    assert next(e for e in entries if e.source == "supergrok").price == INCLUDED_PRICE
    # Reviewed API records: the exact model, priced for the longest prompt.
    for name in ("openai", "xai"):
        api = next(e for e in entries if e.source == name)
        record = verification.verified(name)
        assert api.verified and api.available and api.model == record.model
        assert api.price == record.price()
    monkeypatch.setattr(verification, "VERIFIED_API_IMAGES", {})
    api = (await backend.local_catalog("image", source="api-a"))[0]
    assert not api.available and not api.verified and api.price == UNKNOWN_PRICE


async def test_fal_declared_options_reach_price_and_execution_identically(backend, monkeypatch, tmp_path):
    entry = (await backend.local_catalog("image", source="fal", model="fake/model"))[0]
    monkeypatch.setattr(backend, "reserve", AsyncMock(return_value=True))
    media = tmp_path / "generated.png"
    from tests.core.test_native_image_tool import png
    media.write_bytes(png())
    backend.node.submit.return_value = {"result": {"success": True, "file_path": str(media), "mime_type": "image/png"}}
    from app.core import artifact_store
    monkeypatch.setattr(artifact_store, "ARTIFACTS_DIR", tmp_path / "artifacts")
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "fal", "model": entry.model,
        "options": {"num_images": 2, "size": "wide"}}, CONTEXT)
    assert output["status"] == "completed"
    backend.fal_price.assert_awaited_with("fake/model", {"num_images": 2, "size": "wide"}, prompt="tree", fresh=True, key="test-fal-key")
    backend.node.submit.assert_awaited_once()
    assert backend.node.submit.await_args.kwargs == {"credential": "test-fal-key"}, "the key that priced it pays for it"
    assert backend.node.submit.await_args.args[:2] == ("runFalModel", {
        "endpoint_id": "fake/model", "output_type": "image", "input": {"prompt": "tree", "num_images": 2, "size": "wide"}, "file_inputs": []})


@pytest.mark.parametrize("options", [{"size": "bad"}, {"num_images": True}, {"num_images": 5}, {"unknown": 1}, {"prompt": "injected"}])
async def test_declared_options_are_enforced_before_submit(backend, options):
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "fal", "model": "fake/model", "options": options}, CONTEXT)
    assert output["status"] == "refused"
    backend.node.submit.assert_not_awaited()


@pytest.mark.parametrize("source,kind,options", [
    ("chatgpt", "image", {"size": "1024x1024"}),
    ("supergrok", "image", {"size": "2k"}),
    ("supergrok", "video", {"duration": 2}),
    ("supergrok", "video", {"model": "unverified"}),
])
async def test_only_exact_verified_subscription_combinations(backend, source, kind, options):
    output = await Resolver(backend).generate(kind, {"prompt": "tree", "source": source, "options": options}, CONTEXT)
    assert output["status"] == "refused"
    assert "verified" in output["error"] or "separately" in output["error"]
    backend.node.submit.assert_not_awaited()


async def test_api_user_cannot_discover_owner_plans_or_peers(backend, monkeypatch):
    from app.network import generation
    peer_catalog = AsyncMock()
    monkeypatch.setattr(generation, "catalog", peer_catalog)
    backend.context = replace(CONTEXT, owner=False, api_user_id="user-a")
    backend.local_only = False
    assert {c.source for c in await backend.catalog("image")} == {"fal"}
    peer_catalog.assert_not_awaited()
    assert await backend.catalog("image", source="plan-a") == []


def not_estimated_by_fal(monkeypatch, model="fake/model", output_type="image"):
    """fal has said it cannot estimate ``model``: only then is its listed rate a price."""
    from app.services.fal_catalog import CatalogModel, catalog_service
    row = CatalogModel(model, "Fake", f"text-to-{output_type}", "", output_type=output_type, details_for="",
                       no_estimate_at=9e9)
    monkeypatch.setattr(catalog_service, "_cache", [row])
    return row


async def test_flat_fal_prices_count_canonical_options_and_unknown_is_not_zero(backend, monkeypatch):
    # Exercise the real pricing adapter, not the fixture's priced catalog.
    not_estimated_by_fal(monkeypatch)
    monkeypatch.delattr(backend, "fal_price")
    response = {"prices": [{"endpoint_id": "fake/model", "unit_price": "0.05", "unit": "image", "currency": "USD"}]}
    requests = []
    def transport(request):
        requests.append(request)
        return httpx.Response(200, json=response)
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(transport), **kw))
    price = await backend.fal_price("fake/model", {"num_images": 3})
    assert price == {**PRICE, "total": "0.15"}
    assert requests[0].url.params["endpoint_id"] == "fake/model"
    response["prices"][0]["unit"] = "megapixel"
    from app.services import fal_pricing
    fal_pricing.rates.clear()  # rates are cached; a changed rate is a fresh read
    price = await backend.fal_price("fake/model", {})
    assert {k: price[k] for k in UNKNOWN_PRICE} == UNKNOWN_PRICE
    assert price["reason"] == "needs_option" and price["rate"] == {"amount": "0.05", "unit": "megapixel"}


async def test_admission_prices_from_a_fresh_rate_never_the_discovery_cache(backend, monkeypatch):
    # Discovery cached $0.05; fal then raised the rate to $0.50. Preparing a run
    # (cap, confirmation, the peer's equality check) must see $0.50, and a
    # failed read at admission is unknown, never the cached figure.
    not_estimated_by_fal(monkeypatch)
    monkeypatch.delattr(backend, "fal_price")
    reply = {"status": 200, "unit_price": "0.05"}
    def transport(request):
        row = {"endpoint_id": "fake/model", "unit_price": reply["unit_price"], "unit": "image", "currency": "USD"}
        return httpx.Response(reply["status"], json={"prices": [row]})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(transport), **kw))
    entry = (await backend.local_catalog("image", source="fal", model="fake/model"))[0]
    assert entry.price["total"] == "0.05"
    reply["unit_price"] = "0.50"
    assert (await backend.local_catalog("image", source="fal", model="fake/model"))[0].price["total"] == "0.05"
    assert (await backend.prepare(entry, {}, "tree")).price["total"] == "0.50"
    reply["status"] = 500
    price = (await backend.prepare(entry, {}, "tree")).price
    assert price["total"] is None and price["reason"] == "pricing_request_failed"


async def test_a_named_run_or_quote_never_waits_on_the_listing_rate_lock(backend, monkeypatch):
    # A catalog page holding the rate cache's lock (a slow listing) must not
    # hold up a named run, /quote, a save-time quote or the tool's remember:
    # each resolves its one candidate without listing rates, then prices it fresh.
    import asyncio
    from app.api import generation_choices
    from app.services import fal_pricing
    not_estimated_by_fal(monkeypatch)
    monkeypatch.delattr(backend, "fal_price")
    def transport(request):
        return httpx.Response(200, json={"prices": [
            {"endpoint_id": "fake/model", "unit_price": "0.05", "unit": "image", "currency": "USD"}]})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(transport), **kw))
    monkeypatch.setattr(backend, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(backend, "execute", AsyncMock(return_value={"success": True, "image_url": "/a"}))
    fal_pricing.rates.clear()
    choice = {"source": "fal", "account": "fal-ai", "worker": "worker-a", "model": "fake/model", "options": {}}
    async with fal_pricing.rates._lock:
        entry = (await asyncio.wait_for(backend.local_catalog("image", source="fal", model="fake/model",
                                                              listing_prices=False), 1))[0]
        # Schema and availability are unchanged; only the listing price is skipped.
        assert entry.available and entry.reason is None and entry.schema["fields"]
        assert entry.price["total"] is None
        output = await asyncio.wait_for(Resolver(backend).generate(
            "image", {"prompt": "tree", "source": "fal", "model": "fake/model"}, CONTEXT), 2)
        assert output["status"] == "completed" and output["price"]["total"] == "0.05"
        quoted = await asyncio.wait_for(generation_choices.quote_choice("image", choice, CONTEXT), 2)
        assert quoted["ok"] and quoted["priced"] and quoted["price"]["total"] == "0.05"
    assert fal_pricing.rates._cache == {}
    # Discovery still lists the cached listing price.
    listed = (await backend.local_catalog("image", source="fal", model="fake/model"))[0]
    assert listed.price["total"] == "0.05" and fal_pricing.rates._cache


async def test_plan_image_is_included_and_reserves_nothing(backend, monkeypatch):
    from decimal import Decimal
    from app.network import generation
    reserve = AsyncMock(return_value=True)
    monkeypatch.setattr(generation, "reserve", reserve)
    execute = AsyncMock(return_value={"success": True, "image_url": "/a"})
    monkeypatch.setattr(backend, "execute_local", execute)
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "plan-a"}, CONTEXT)
    assert output["status"] == "completed" and output["price"] == INCLUDED_PRICE
    reserve.assert_awaited_once_with(Decimal("0"))
    execute.assert_awaited_once()


async def test_unpriced_plan_is_not_submitted_even_when_confirmed(backend, monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(backend, "execute", execute)
    original = backend.local_catalog
    async def unpriced(*args, **kw):
        return [replace(c, price=dict(UNKNOWN_PRICE)) for c in await original(*args, **kw)]
    monkeypatch.setattr(backend, "local_catalog", unpriced)
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "plan-a", "confirmed": True}, CONTEXT)
    assert output["reason"] == "price_unavailable"
    execute.assert_not_awaited()


async def test_selected_chatgpt_account_produces_session_artifact(backend, monkeypatch, tmp_path):
    import base64
    from app.core import artifact_store
    from app.core.provider import native_images, subscription_images
    from app.db import database, artifacts
    from tests.core.test_native_image_tool import png

    entry = (await backend.local_catalog("image", source="plan-a"))[0]
    entry.price = dict(PRICE)  # Fake a trusted quote; production has none yet.
    monkeypatch.setattr(backend, "catalog", AsyncMock(return_value=[entry]))
    monkeypatch.setattr(backend, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(database, "get_model_provider", lambda *args, **kw: {"id": "plan-a", "provider_type": "chatgpt", "default_model": "text-model"})
    monkeypatch.setattr(subscription_images, "_text_model", lambda row: row["default_model"])
    open_client = AsyncMock(return_value=(object(), None))
    monkeypatch.setattr(subscription_images, "_open_client", open_client)
    requests = []
    async def stream(client, request, items, usage):
        requests.append(request)
        items.append({"result": base64.b64encode(png()).decode(), "status": "completed"})
        return None
    monkeypatch.setattr(native_images, "stream_images", stream)
    monkeypatch.setattr(artifact_store, "ARTIFACTS_DIR", tmp_path / "artifacts")
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "plan-a"}, CONTEXT)
    assert output["status"] == "completed"
    open_client.assert_awaited_once_with("plan-a")
    assert requests[0].model == "text-model"
    assert requests[0].tools[0]["output_format"] == "png"
    url = output["result"]["image_url"]
    digest = url.split("/artifacts/")[1].split("?")[0]
    assert artifacts.get_artifact(digest)["created_by_session"] == CONTEXT.session_id
    assert artifact_store.artifact_path(digest).read_bytes() == png()
    backend.node.submit.assert_not_awaited()


async def test_chat_generation_cannot_upload_arbitrary_local_file(backend, monkeypatch):
    from app.services.fal_schema import schema_service
    schema = ModelSchema("fake/model", [ParamField("prompt", is_primary_text=True), ParamField("image_url", type="file")], "prompt")
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    backend.context = replace(CONTEXT, chat_mode=True)
    output = await Resolver(backend).generate("image", {"prompt": "tree", "source": "fal", "model": "fake/model",
        "options": {"image_url": "/outside-uploads/private.png"}}, backend.context)
    assert output["status"] == "refused"
    assert "chat uploads" in output["error"]
    backend.node.submit.assert_not_awaited()


@pytest.fixture
def chat_uploads(monkeypatch, tmp_path):
    from app.core.config import settings
    monkeypatch.setattr(type(settings), "effective_workspace_dir", property(lambda self: tmp_path))
    uploads = tmp_path / "chat-uploads"
    uploads.mkdir()
    (uploads / "a.png").write_bytes(b"x")
    (tmp_path / "secret.png").write_bytes(b"x")
    (uploads / "link.png").symlink_to(tmp_path / "secret.png")
    return uploads


async def prepared_in_chat(backend, monkeypatch, options):
    from app.services.fal_schema import schema_service
    schema = ModelSchema("fake/model", [ParamField("prompt", is_primary_text=True),
                                        *(ParamField(name, type="json") for name in options)], "prompt")
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    monkeypatch.setattr(backend, "fal_price", AsyncMock(return_value=dict(UNKNOWN_PRICE)))
    backend.context = replace(CONTEXT, chat_mode=True)
    candidate = Candidate("fal", "fal-ai", backend.local_worker(), "fake/model", "image", False)
    return (await backend.prepare(candidate, options, "/etc/passwd")).options


@pytest.mark.parametrize("wrap", [
    lambda path: {"image_url": path},
    lambda path: {"image_urls": ["https://example.invalid/a.png", path]},
    lambda path: {"elements": [{"frontal_image_url": path}]},
    lambda path: {"history": [{"parts": [{"file_urls": [[path]]}]}]},
    lambda path: {"mask_url": path}, lambda path: {"mesh_url": path}, lambda path: {"model_url": path},
    lambda path: {"start_frame_url": path}, lambda path: {"keyframes": [path]}, lambda path: {"tracks": [{"url": path}]},
])
async def test_chat_reads_no_local_file_outside_uploads_at_any_depth(backend, monkeypatch, chat_uploads, wrap):
    outside = chat_uploads.parent / "secret.png"
    for path in (str(outside), "secret.png", "../secret.png", "chat-uploads/../secret.png", "chat-uploads/link.png",
                 outside.as_uri(), "FILE:" + str(outside), f"file:///../chat-uploads/%2e%2e{outside}", " " + str(outside)):
        with pytest.raises(ValueError, match="chat uploads"):
            await prepared_in_chat(backend, monkeypatch, wrap(path))


async def test_a_file_input_is_guarded_by_its_declaration_not_its_name(backend, monkeypatch, chat_uploads):
    from app.services.fal_schema import schema_from_input, schema_service

    schema = schema_from_input("fake/model", {"type": "object", "properties": {
        "song": {"type": "string", "format": "uri"}, "image_path": {"type": "string", "format": "uri"},
        "image_description": {"type": "string"}, "lora_path": {"type": "string", "description": "URL or Hugging Face ID of the weights"}}})
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    monkeypatch.setattr(backend, "fal_price", AsyncMock(return_value=dict(UNKNOWN_PRICE)))
    backend.context = replace(CONTEXT, chat_mode=True)
    candidate = Candidate("fal", "fal-ai", backend.local_worker(), "fake/model", "audio", False)
    for name in ("song", "image_path"):
        with pytest.raises(ValueError, match="chat uploads"):
            await backend.prepare(candidate, {name: "secret.png"}, "")
        with pytest.raises(ValueError, match=f"Local file not found .{name}"):
            await backend.prepare(candidate, {name: "chat-uploads/gone.png"}, "")
    assert (await backend.prepare(candidate, {"lora_path": "owner/repo"}, "")).options == {"lora_path": "owner/repo"}
    prepared = await backend.prepare(candidate, {"song": "chat-uploads/a.png", "image_description": "secret.png"}, "")
    assert prepared.options == {"song": str(chat_uploads / "a.png"), "image_description": "secret.png"}
    # As a version that did not resolve paths recorded it, to find a job bought then.
    # The Node worker reads by the same answer, never by its own.
    run = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(backend, "run_fal", run)
    await backend.execute_local(prepared, "", backend.context)
    assert run.await_args.args[1]["file_inputs"] == ["image_path", "song"]


async def test_chat_uploads_reach_the_worker_as_the_checked_path(backend, monkeypatch, chat_uploads):
    upload = str(chat_uploads / "a.png")
    options = {"image_urls": ["chat-uploads/a.png", upload, "https://example.invalid/a.png"], "image_size": "square_hd",
               "loras": [{"path": "owner/repo", "scale": 1}], "elements": [{"mask_url": "chat-uploads/a.png"}]}
    assert await prepared_in_chat(backend, monkeypatch, options) == {
        **options, "image_urls": [upload, upload, "https://example.invalid/a.png"], "elements": [{"mask_url": upload}]}
    with pytest.raises(ValueError, match="chat uploads"):
        await prepared_in_chat(backend, monkeypatch, {"loras": [{"path": str(chat_uploads.parent / "secret.png")}]})


async def test_a_missing_local_file_is_refused_before_it_is_priced(backend, monkeypatch, chat_uploads):
    async def prepare(options, chat_mode=False):
        await prepared_in_chat(backend, monkeypatch, {name: "https://example.invalid/a.png" for name in options})
        backend.context, backend.fal_price = replace(CONTEXT, chat_mode=chat_mode), AsyncMock(return_value=dict(UNKNOWN_PRICE))
        return await backend.prepare(Candidate("fal", "fal-ai", backend.local_worker(), "fake/model", "image", False), options, "x")

    backend.node.cwd = str(chat_uploads.parent)
    here = {"image_url": "secret.png", "mask_url": (chat_uploads / "a.png").as_uri(), "audio_url": "QUJD" * 100,
            "loras": [{"path": "owner/repo"}]}
    assert (await prepare(here)).options == here
    for gone in ("gone.png", str(chat_uploads), "file://elsewhere/a.png", "~/a.png"):
        with pytest.raises(ValueError, match=r"Local file not found \(image_urls: .*\)\. Nothing was submitted"):
            await prepare({"elements": [{"image_urls": [gone]}]})
        backend.fal_price.assert_not_awaited()
    # A chat learns that its own upload is missing, never whether a file outside them exists.
    with pytest.raises(ValueError, match=r"^Local file not found \(image_url\)\. Nothing was submitted\.$"):
        await prepare({"image_url": "chat-uploads/gone.png"}, chat_mode=True)
    outside = []
    for path in ("secret.png", "no-such-secret.png"):
        with pytest.raises(ValueError) as refused:
            await prepare({"image_url": path}, chat_mode=True)
        outside.append(str(refused.value))
    assert outside[0] == outside[1]


def test_chat_guard_and_price_requests_name_the_same_local_files_as_the_node_worker(chat_uploads):
    import json
    from app.services.fal_pricing import estimate_input
    from app.services.fal_schema import SAMPLE_MEDIA
    from app.services.generation_sources import _chat_media
    plain = ModelSchema("fake/model", [], None)
    fixture = Path(__file__).parents[2] / "tools/tests/fixtures/local-file-rule.json"
    for key, value, local, *declared in json.loads(fixture.read_text(encoding="utf-8")):
        # A price request carries neither a path nor a file's bytes.
        kept, files = not local and not value.startswith("data:"), None
        if declared:  # what the model says of the input decides, whatever its name
            files = {key: None} if declared[0] else {}
            model = ModelSchema("fake/model", [ParamField(key, "file" if declared[0] else "integer", is_file=declared[0])], None)
            assert estimate_input(model, {key: value}, None)[0] == {key: value if kept else SAMPLE_MEDIA}
        else:
            assert estimate_input(plain, {"nested": [{key: value}]}, None)[0]["nested"] == [{key: value if kept else SAMPLE_MEDIA}]
        if local and value != "chat-uploads/a.png":
            with pytest.raises(ValueError, match="chat uploads"):
                _chat_media({key: value}, files=files)
        else:
            assert _chat_media({key: value}, files=files) == {key: str(chat_uploads / "a.png") if local else value}


# ---- Stored Native generation settings decide eligibility (#377 recovery) ----

def store(provider_id, raw):
    from app.db import database
    database.set_system_setting(f"native_generation:{provider_id}", raw)


async def test_missing_settings_row_keeps_provider_defaults_including_supergrok_video(backend):
    video = await backend.local_catalog("video", source="plan-b")
    assert [(e.source, e.available, e.price["total"]) for e in video] == [("supergrok", True, "0.02")]
    assert {e.source for e in await backend.local_catalog("image") if e.available} >= {"chatgpt", "supergrok"}


async def test_unreadable_settings_json_disables_video_but_keeps_verified_image(backend):
    store("plan-b", "{not json")
    disabled = await backend.local_catalog("video", source="plan-b")
    assert len(disabled) == 1 and disabled[0].verified and not disabled[0].available
    assert disabled[0].price["total"] == "0.02"
    image = await backend.local_catalog("image", source="plan-b")
    assert [e.options for e in image] == [{"size": "1k", "quality": None, "format": "jpeg"}]


@pytest.mark.parametrize("raw", ["{not json", '{"image": null, "video": null}'])
async def test_disabled_supergrok_video_never_spends_without_confirmation(backend, monkeypatch, raw):
    # The owner disabled SuperGrok video (or recovery did): a $0.02 video,
    # under the confirmation threshold, must still not be submitted.
    from app.core.provider import native_video
    submit = AsyncMock()
    monkeypatch.setattr(native_video, "generate", submit)
    reserve = AsyncMock(return_value=True)
    monkeypatch.setattr(backend, "reserve", reserve)
    store("plan-b", raw)
    output = await Resolver(backend).generate("video", {"prompt": "tree", "source": "plan-b"}, CONTEXT)
    assert output["status"] == "refused"
    submit.assert_not_awaited()
    reserve.assert_not_awaited()


async def test_settings_disabled_after_quote_block_submission(backend, monkeypatch):
    from app.core.provider import native_video
    submit = AsyncMock()
    monkeypatch.setattr(native_video, "generate", submit)
    entry = (await backend.local_catalog("video", source="plan-b"))[0]
    store("plan-b", '{"image": null, "video": null}')
    output = await backend.execute_local(entry, "tree", CONTEXT)
    assert output["success"] is False
    submit.assert_not_awaited()


async def test_source_names_are_case_insensitive(backend, monkeypatch):
    monkeypatch.setattr(backend, "reserve", AsyncMock(return_value=True))
    for source in ("FAL", "Fal.AI", "fal"):
        output = await Resolver(backend).generate("image", {"prompt": "tree", "source": source, "model": "fake/model"},
                                                  replace(CONTEXT, session_id=None))
        assert output["status"] == "completed", source
    catalog = await Resolver(backend).catalog("video", source="SuperGrok")
    assert [o["source"] for o in catalog["options"]] == ["supergrok"]
    # Account IDs stay exact: a differently cased ID is another account.
    assert (await Resolver(backend).catalog("video", source="PLAN-B"))["options"] == []


async def test_remote_unknown_outcome_keeps_do_not_retry_instruction(backend, monkeypatch):
    from app.network import generation
    async def unreachable(*args, **kw):
        raise ValueError("The account-holding worker did not confirm the outcome. Do not automatically retry a generation submission.")
    monkeypatch.setattr(generation, "execute", unreachable)
    remote = Candidate("fal", "fal-ai", "worker-b", "fake/model", "image", False, price=dict(PRICE))
    output = await backend.execute(remote, "tree", CONTEXT)
    assert output["success"] is False and DO_NOT_RETRY in output["error"]
