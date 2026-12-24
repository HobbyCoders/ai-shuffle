"""The fal catalog file: what is read once, what is read again, and what survives
a failure. fal is a fake server with its real reply shapes; nothing leaves the process."""
import asyncio
import json

import httpx
import pytest

from app.services import fal_catalog, fal_pricing, fal_schema
from app.services.fal_pricing import estimate, typical_cost  # the real ones (conftest stubs the module's)

KEY = "test-fal-key"
VIDEO, IMAGE, DEAD = "vendor/video", "vendor/image", "vendor/dead"


def openapi(endpoint, fields, required=("prompt",)):
    return {
        "openapi": "3.1.0", "info": {"title": endpoint},
        "components": {"schemas": {
            "QueueStatus": {"type": "object", "properties": {"status": {"type": "string"}}},
            "Input": {"type": "object", "properties": fields, "required": list(required)},
            "File": {"type": "object", "properties": {"url": {"type": "string"}}},
            "Output": {"type": "object", "properties": {"video": {"$ref": "#/components/schemas/File"}}}}},
        "paths": {
            f"/{endpoint}/requests/{{request_id}}": {"get": {"responses": {"200": {"content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/Output"}}}}}}},
            f"/{endpoint}": {"post": {"requestBody": {"content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/Input"}}}}}}}}


class Fal:
    """fal's listing, find mode, rates and estimates."""

    def __init__(self):
        text = {"prompt": {"type": "string"}}
        self.models = {
            VIDEO: ["text-to-video", "2026-12-01", openapi(VIDEO, {**text, "resolution": {"type": "string", "default": "720p"}})],
            IMAGE: ["text-to-image", "2026-12-01", openapi(IMAGE, text)],
            DEAD: ["text-to-image", "2026-12-01", None]}
        self.hidden = set()   # runnable, but not in the listing
        self.rates = {VIDEO: ("0.06", "seconds"), IMAGE: ("0.05", "images")}
        self.estimates = {VIDEO: "0.84"}
        self.calls, self.fail = [], {}
        self.listing = {}     # overrides of the listing reply
        self.hold = {}        # step: event its replies wait for

    def entry(self, endpoint, expand=False):
        category, updated, document = self.models[endpoint]
        # An empty description, as some real models have.
        found = {"endpoint_id": endpoint, "metadata": {"display_name": endpoint, "category": category, "description": "",
                                                       "status": "active", "updated_at": updated}}
        return {**found, "openapi": document} if expand and document else found

    async def __call__(self, request):
        path, ids = request.url.path, request.url.params.get_list("endpoint_id")
        body = json.loads(request.content) if request.content else {}
        step = ("typical" if "estimate_type" in body else "estimate" if path.endswith("/estimate") else
                "rates" if path.endswith("/pricing") else "details" if ids else "listing")
        self.calls.append((step, ids or [i["endpoint_id"] for i in body.get("items", [])] or list(body.get("endpoints", []))))
        if step in self.hold:
            await self.hold[step].wait()
        if step in self.fail:
            return self.fail[step]
        if step == "listing":
            return httpx.Response(200, json={"models": [self.entry(e) for e in self.models if e not in self.hidden],
                                             "has_more": False, **self.listing})
        if step == "details":
            return httpx.Response(200, json={"models": [self.entry(e, True) for e in ids if e in self.models]})
        if step == "rates":
            if any(e not in self.rates for e in ids):
                return httpx.Response(404, json={"error": {"type": "not_found"}})
            return httpx.Response(200, json={"prices": [
                {"endpoint_id": e, "unit_price": float(self.rates[e][0]), "unit": self.rates[e][1], "currency": "USD"} for e in ids]})
        if (step == "typical") == ("expand" in request.url.params) and step in ("typical", "estimate"):
            return httpx.Response(400, json={"error": {"type": "validation_error"}})
        if step == "typical":
            return httpx.Response(200, json={"total_cost": 33.33, "currency": "USD"})
        return httpx.Response(200, json={"items": [
            {"endpoint_id": i["endpoint_id"], "status": "complete", "error": None, "cost_total": self.estimates[i["endpoint_id"]],
             "per_request": {"confidence": "exact", "components": []}} if i["endpoint_id"] in self.estimates else
            {"endpoint_id": i["endpoint_id"], "status": "unavailable", "error": {"type": "not_supported", "errors": []}}
            for i in body["items"]]})

    def asked(self, step):
        return sorted(e for s, ids in self.calls if s == step for e in ids)


@pytest.fixture
def fal(monkeypatch):
    from app.core import fal_credential

    server, real = Fal(), httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(server), **kw))
    monkeypatch.setattr(fal_pricing, "estimate", estimate)
    monkeypatch.setattr(fal_pricing, "typical_cost", typical_cost)
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: KEY)
    for pause in ("DETAIL_PAUSE", "RATE_PAUSE", "ESTIMATE_PAUSE", "TYPICAL_PAUSE"):
        monkeypatch.setattr(fal_catalog, pause, 0)
    return server


@pytest.fixture
def catalog(tmp_path):
    """The app's shared catalog (the schema service reads it too)."""
    service = fal_catalog.catalog_service
    service.start(tmp_path / fal_catalog.FILE_NAME)
    return service


async def settle(service):
    """Let the background work finish, then save, as a clean shutdown does."""
    for name in ("_refresh_task", "_fill_task"):
        if task := getattr(service, name):
            await asyncio.wait_for(task, 5)
    await service.stop()


def restart(service):
    """Another process starting on the same file."""
    path = service._path
    fal_schema.schema_service._cache.clear()
    fal_pricing.rates.clear()
    vars(service).update(vars(fal_catalog.FalCatalogService()))
    return service.start(path)


async def built(service):
    await service.ensure()
    await settle(service)
    return service


async def test_the_first_build_waits_for_the_listing_only_then_reads_each_model_once(fal, catalog):
    fal.hold["details"] = asyncio.Event()
    await asyncio.wait_for(catalog.ensure(), 5)
    assert catalog.model_count == 3 and not fal.asked("rates")
    fal.hold["details"].set()
    await settle(catalog)
    assert fal.asked("details") == sorted([DEAD, IMAGE, VIDEO])
    # The model with no published inputs is set aside before rates are read:
    # one unknown endpoint would answer 404 for the whole batch.
    assert fal.asked("rates") == sorted([IMAGE, VIDEO])
    video, image, dead = (catalog.get(e) for e in (VIDEO, IMAGE, DEAD))
    assert video.price["total"] == "0.84" and video.supports_estimate  # not the 0.06 base rate
    assert image.price["total"] == "0.05" and image.supports_estimate is False
    assert dead.unavailable == fal_catalog.NO_INPUTS
    assert set(json.loads(video.output_schema)["components"]["schemas"]) == {"File"}


async def test_a_restart_serves_the_file_and_reads_nothing(fal, catalog):
    await built(catalog)
    text = catalog._path.read_text()
    assert KEY not in text and json.loads(text)["version"] == fal_catalog.FILE_VERSION
    fal.calls.clear()
    assert restart(catalog) == 3
    await built(catalog)
    assert fal.calls == []
    assert catalog.get(VIDEO).price["total"] == "0.84" and catalog.get(IMAGE).typical is None
    assert fal_schema.schema_service.peek(VIDEO).defaults() == {"resolution": "720p"}


async def test_only_new_and_changed_models_are_read_again_and_retired_ones_go(fal, catalog):
    await built(catalog)
    fal.calls.clear()
    fal.models[IMAGE][1] = "2026-12-24"
    fal.rates[IMAGE] = ("0.07", "images")
    fal.models["vendor/new"] = ["text-to-image", "2026-12-24", openapi("vendor/new", {"prompt": {"type": "string"}})]
    fal.rates["vendor/new"] = ("0.01", "images")
    del fal.models[DEAD]
    catalog._last_refresh = 0
    await built(catalog)
    assert catalog.last_changes == {"new": 1, "changed": 1, "removed": 1}
    assert fal.asked("details") == fal.asked("rates") == [IMAGE, "vendor/new"]
    assert catalog.get(DEAD) is None and catalog.get(IMAGE).price["total"] == "0.07"


async def test_a_stale_catalog_is_served_at_once_and_refreshed_once_behind_it(fal, catalog):
    await built(catalog)
    catalog._last_refresh = 0
    fal.calls.clear()
    fal.hold["listing"] = asyncio.Event()
    await asyncio.wait_for(asyncio.gather(*(catalog.ensure() for _ in range(5))), 5)
    assert catalog.model_count == 3 and catalog.is_stale
    fal.hold["listing"].set()
    await settle(catalog)
    assert [step for step, _ in fal.calls] == ["listing"]


@pytest.mark.parametrize("reply,error", [
    (httpx.Response(200, json={"models": [], "has_more": False}), "fal.ai returned no models"),
    (httpx.Response(503), "fal.ai answered HTTP 503"),
])
async def test_an_empty_or_failed_listing_removes_nothing(fal, catalog, reply, error):
    await built(catalog)
    fal.fail["listing"] = reply
    assert await catalog.refresh_with_status(KEY) == (3, error)
    assert restart(catalog) == 3


async def test_an_incomplete_listing_removes_nothing_and_stays_stale(fal, catalog):
    await built(catalog)
    catalog._last_refresh = 0
    del fal.models[DEAD]
    fal.listing = {"has_more": True, "next_cursor": None}
    count, error = await catalog.refresh_with_status(KEY)
    assert count == 3 and "incomplete" in error and catalog.is_stale


async def test_reading_resumes_where_it_stopped(fal, catalog, monkeypatch):
    monkeypatch.setattr(fal_catalog, "DETAIL_BATCH", 1)
    monkeypatch.setattr(fal_catalog, "MAX_FAILURES", 1)
    fal.fail["rates"] = httpx.Response(429, headers={"Retry-After": "60"})
    await built(catalog)
    assert len(fal.asked("details")) == 3 and catalog.get(IMAGE).price is None
    fal.calls.clear()
    fal.fail.clear()
    restart(catalog)
    await built(catalog)
    assert fal.asked("listing") == fal.asked("details") == [] and fal.asked("rates") == [IMAGE, VIDEO]
    assert catalog.get(IMAGE).price["total"] == "0.05"


async def test_a_rate_limit_is_waited_out_as_long_as_fal_says(fal, catalog, monkeypatch):
    pauses, sleep = [], asyncio.sleep

    async def record(seconds, *a):
        pauses.append(seconds)
        if seconds == 41:
            fal.fail.clear()
        await sleep(0)
    monkeypatch.setattr(fal_catalog.asyncio, "sleep", record)
    fal.fail["details"] = httpx.Response(429, headers={"Retry-After": "41"})
    await built(catalog)
    assert 41 in pauses and catalog.get(VIDEO).price["total"] == "0.84"


@pytest.mark.parametrize("content", [b"", b"{not json", b'{"version": 1}', b'{"version": 99, "models": []}', b'[]', b"\xff\xfe"])
async def test_a_damaged_or_other_version_file_is_rebuilt(fal, catalog, content):
    catalog._path.write_bytes(content)
    assert restart(catalog) == 0
    await built(catalog)
    assert catalog.model_count == 3 and json.loads(catalog._path.read_text())["version"] == 1


async def test_another_key_never_sees_or_keeps_the_first_ones_prices(fal, catalog, monkeypatch):
    from app.core import fal_credential

    await built(catalog)
    assert catalog.knows(KEY) and not catalog.knows("other-key") and not catalog.knows(None)
    catalog.note_quote(IMAGE, "other-key", False, {"status": "estimated", "total": "9"})
    assert catalog.get(IMAGE).price["total"] == "0.05"
    # The owner changed the key: rates and prices are read again, inputs are not.
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    fal.rates[IMAGE] = ("0.02", "images")
    fal.calls.clear()
    await built(catalog)
    assert fal.asked("details") == [] and catalog.get(IMAGE).price["total"] == "0.02"


async def test_an_unlisted_model_is_looked_up_once_by_its_exact_name(fal, catalog):
    fal.hidden.add(VIDEO)
    await built(catalog)
    fal.calls.clear()
    assert (await catalog.find(VIDEO, KEY)).schema
    assert await catalog.find("vendor/nope", KEY) is None and await catalog.find("vendor/nope", KEY) is None
    assert [ids for step, ids in fal.calls if step == "details"] == [[VIDEO], ["vendor/nope"]]


async def test_a_model_used_before_its_details_are_read_gets_them_now(fal, catalog):
    fal.fail["rates"] = httpx.Response(500)
    await catalog.refresh(KEY)
    catalog._fill_task.cancel()
    schema = await fal_schema.schema_service.get_schema(IMAGE, KEY)
    assert schema.primary_text_field == "prompt" and catalog.get(IMAGE).has_details
    fal.calls.clear()
    await fal_schema.schema_service.get_schema(IMAGE, KEY)
    assert fal.calls == []


async def test_a_list_opened_during_the_first_build_shows_fals_price_not_the_base_rate(fal, catalog):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    fal.hold["details"] = asyncio.Event()  # the background is still at its first step
    await catalog.ensure()
    await asyncio.sleep(0)
    catalog._fill_task.cancel()
    fal.hold.clear()
    fal.fail["estimate"] = httpx.Response(500)
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    listed = (await sources.local_catalog("video", source="fal"))[0].price
    assert listed["total"] is None and listed["reason"] == "pricing_request_failed"  # never $0.06 a second
    fal.fail.clear()
    listed = (await sources.local_catalog("video", source="fal"))[0].price
    assert listed["total"] == "0.84"
    await settle(catalog)


async def test_models_on_screen_are_priced_before_the_rest_is_read(fal, catalog, monkeypatch):
    monkeypatch.setattr(fal_catalog, "DETAIL_BATCH", 1)
    await catalog.ensure()
    catalog.price_soon([IMAGE], KEY)
    await settle(catalog)
    steps = [(step, ids) for step, ids in fal.calls if step != "listing"]
    priced = next(i for i, (step, ids) in enumerate(steps) if step == "estimate" and IMAGE in ids)
    assert priced < max(i for i, (step, _) in enumerate(steps) if step == "details")


async def test_prices_on_screen_older_than_a_day_are_read_behind_the_page(fal, catalog):
    await built(catalog)
    image = catalog.get(IMAGE)
    image.price_at = image.rate_at = 1
    fal.rates[IMAGE] = ("0.09", "images")
    fal.calls.clear()
    catalog.price_soon([IMAGE, VIDEO], KEY)
    assert image.price["total"] == "0.05"  # the page shows what it has
    await settle(catalog)
    assert image.price["total"] == "0.09" and fal.asked("rates") == [IMAGE]


async def test_what_a_run_usually_costs_is_asked_once(fal, catalog):
    fal.rates[IMAGE] = ("0.0008", "compute seconds")
    await built(catalog)
    assert catalog.get(IMAGE).price_view()["typical"] == "0.003333"
    assert catalog.get(IMAGE).price["status"] == "unknown" and catalog.get(IMAGE).price["total"] is None
    fal.calls.clear()
    assert await catalog.typical(IMAGE, KEY) == "0.003333" and fal.calls == []


async def test_without_a_key_only_the_listing_is_read(fal, catalog, monkeypatch):
    from app.core import fal_credential

    monkeypatch.setattr(fal_credential, "api_key", lambda *a: None)
    await built(catalog)
    assert [step for step, _ in fal.calls] == ["listing"] and catalog.model_count == 3


def test_live_endpoints_are_listed_as_unavailable(catalog):
    model = fal_catalog.CatalogModel("vendor/live", "Live", "speech-to-speech", "")
    catalog._cache = [model]
    catalog._changed = lambda: None
    catalog.store_details("vendor/live", {"openapi": {**openapi("vendor/live", {"prompt": {"type": "string"}}), "paths": {}}})
    assert model.unavailable == fal_catalog.LIVE_ONLY and model.schema is None
