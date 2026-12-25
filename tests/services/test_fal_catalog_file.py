"""The fal catalog file: what is read once, what is read again, and what survives
a failure. fal is a fake server with its real reply shapes; nothing leaves the process."""
import asyncio
import json
import time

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
        self.scripted = {}    # endpoint: its next estimates, before ``estimates``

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
            {"endpoint_id": i["endpoint_id"], **self.scripted[i["endpoint_id"]].pop(0)} if self.scripted.get(i["endpoint_id"]) else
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
    # And only what fal cannot estimate needs its rate.
    assert fal.asked("rates") == [IMAGE]
    video, image, dead = (catalog.get(e) for e in (VIDEO, IMAGE, DEAD))
    assert video.price["total"] == "0.84" and catalog.supports_estimate(VIDEO)  # not the 0.06 base rate
    assert image.price["total"] == "0.05" and catalog.supports_estimate(IMAGE) is False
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
    assert fal.asked("listing") == fal.asked("details") == [] and fal.asked("rates") == [IMAGE]
    assert catalog.get(IMAGE).price["total"] == "0.05"


async def test_a_rate_limit_is_waited_out_as_long_as_fal_says(fal, catalog):
    fal.fail["details"] = httpx.Response(429, headers={"Retry-After": "1"})
    await catalog.ensure()
    while not fal.asked("details"):
        await asyncio.sleep(0)
    fal.fail.clear()
    asked, started = len(fal.calls), time.monotonic()
    while len(fal.calls) == asked:
        await asyncio.sleep(0.01)
    assert time.monotonic() - started > 0.9
    await settle(catalog)
    assert catalog.get(VIDEO).price["total"] == "0.84"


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
    # The owner changed the key: rates and prices are read again, inputs are not.
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    fal.rates[IMAGE] = ("0.02", "images")
    fal.calls.clear()
    await built(catalog)
    assert fal.asked("details") == [] and catalog.get(IMAGE).price["total"] == "0.02"


@pytest.mark.parametrize("step,read", [("rates", "_read_rates"), ("estimate", "_read_prices"), ("typical", "_read_typical")])
async def test_an_answer_for_the_old_key_is_not_kept_for_the_new_one(fal, catalog, monkeypatch, step, read):
    from app.core import fal_credential

    fal.rates[IMAGE] = ("0.0008", "compute seconds")
    await built(catalog)
    # A page's own read, which goes on when the background one is stopped.
    monkeypatch.setattr(catalog, "_fill", lambda key: None)
    fal.calls.clear()
    fal.hold[step] = asyncio.Event()
    waiting = asyncio.create_task(getattr(catalog, read)([catalog.get(VIDEO), catalog.get(IMAGE)], KEY))
    while not fal.asked(step):
        await asyncio.sleep(0)
    # The owner's key changes while fal is still answering for the first one.
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    await catalog.ensure()
    fal.hold.pop(step).set()
    await waiting
    video, image = catalog.get(VIDEO), catalog.get(IMAGE)
    assert catalog.knows("other-key")
    assert (video.rate, video.price, image.rate, image.price, image.typical) == (None,) * 5
    await catalog.stop()

async def test_a_new_key_stops_reading_with_the_old_one_and_starts_at_once(fal, catalog, monkeypatch):
    from app.core import fal_credential

    monkeypatch.setattr(fal_catalog, "RATE_PAUSE", 60)
    fal.hold["estimate"] = asyncio.Event()
    await catalog.ensure()
    while not fal.asked("estimate"):
        await asyncio.sleep(0)
    old = catalog._fill_task
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    fal.estimates[VIDEO] = "0.42"
    await catalog.ensure()
    fal.hold.pop("estimate").set()
    await settle(catalog)
    assert old.cancelled() and restart(catalog) == 3 and catalog.knows("other-key")
    assert catalog.get(VIDEO).price["total"] == "0.42" and catalog.get(IMAGE).price["total"] == "0.05"


@pytest.mark.parametrize("asked", [True, False], ids=["the catalog is read", "nobody asks"])
async def test_without_a_key_reading_stops_until_there_is_one_again(fal, catalog, monkeypatch, asked):
    from app.core import fal_credential

    async def until(done):
        while not done():
            await asyncio.sleep(0)

    monkeypatch.setattr(fal_catalog, "DETAIL_BATCH", 1)
    fal.hold["details"] = asyncio.Event()
    await catalog.ensure()
    await asyncio.wait_for(until(lambda: fal.asked("details")), 5)
    reading = catalog._fill_task
    # Turned off, or its key removed, while the first of several batches is out.
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: None)
    if asked:
        await catalog.ensure()
    fal.hold.pop("details").set()
    await asyncio.wait([reading], timeout=5)
    assert len(fal.asked("details")) == 1 and {step for step, _ in fal.calls} == {"listing", "details"}
    assert not catalog.knows(KEY) and catalog.model_count == 3
    await catalog.ensure()
    assert catalog._fill_task is None or catalog._fill_task.done()
    # On again: reading goes on where it stopped.
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: KEY)
    await catalog.key_changed()
    await settle(catalog)
    assert catalog.get(VIDEO).price["total"] == "0.84" and catalog.get(IMAGE).price["total"] == "0.05"


async def test_a_refresh_that_ends_after_fal_was_turned_off_reads_nothing_more(fal, catalog, monkeypatch):
    from app.core import fal_credential

    await built(catalog)
    fal.models[IMAGE][1] = "2026-12-24"
    catalog._last_refresh = 0
    fal.hold["listing"] = asyncio.Event()
    await catalog.ensure()
    while fal.asked("listing") is None or [step for step, _ in fal.calls].count("listing") < 2:
        await asyncio.sleep(0)
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: None)
    await catalog.key_changed()
    assert [catalog.get(e).price for e in (VIDEO, IMAGE)] == [None, None], "account prices go with the key"
    fal.calls.clear()
    fal.hold.pop("listing").set()
    await settle(catalog)
    assert fal.calls == [] and catalog.get(IMAGE).updated_at == "2026-12-24"
    assert not catalog.knows(KEY) and restart(catalog) == 3 and catalog.get(VIDEO).price is None


async def test_the_rest_of_a_listing_is_read_without_a_key_that_was_turned_off(fal, catalog, monkeypatch):
    from app.core import fal_credential

    keys, answer = [], Fal.__call__

    async def listing(server, request):
        keys.append(request.headers.get("Authorization"))
        monkeypatch.setattr(fal_credential, "api_key", lambda *a: None)
        fal.listing = {} if request.url.params.get("cursor") else {"has_more": True, "next_cursor": "2"}
        return await answer(server, request)
    monkeypatch.setattr(Fal, "__call__", listing)
    await built(catalog)
    assert keys == [f"Key {KEY}", None] and catalog.model_count == 3


async def test_estimates_come_before_rates_and_the_models_on_screen_before_the_rest(fal, catalog, monkeypatch):
    from app.core import fal_credential

    text = {"prompt": {"type": "string"}}
    for i in range(30):
        name = f"vendor/m{i:02}"
        fal.models[name] = ["text-to-image", "2026-12-01", openapi(name, text)]
        (fal.estimates if i % 2 else fal.rates)[name] = "0.5" if i % 2 else ("0.05", "images")
    await built(catalog)
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    catalog._use_key("other-key")
    fal.calls.clear()
    monkeypatch.setattr(fal_catalog, "RATE_PAUSE", 60)
    monkeypatch.setattr(fal_pricing, "BATCH", 4)
    shown = ["vendor/m25", "vendor/m26", "vendor/m28", "vendor/m29"]
    catalog.price_soon(shown, "other-key")

    async def until_priced(names):
        while not all(catalog.get(n).price for n in names):
            await asyncio.sleep(0)
    await asyncio.wait_for(until_priced(shown), 5)
    # A model fal estimates needs no rate; fal answers few of those questions.
    steps = [step for step, _ in fal.calls]
    assert steps.index("estimate") < steps.index("rates") and not set(fal.asked("rates")) & set(fal.estimates)
    assert set(fal.calls[steps.index("rates")][1]) >= {"vendor/m26", "vendor/m28"}
    assert catalog.progress("other-key") == {"reading": True, "missing": 16 - 4}
    # A page opened while the background waits out a limit does not wait with it.
    catalog.get("vendor/m03").price, catalog.get("vendor/m03").price_at = None, 0
    catalog.price_soon(["vendor/m03"], "other-key")
    await asyncio.wait_for(until_priced(["vendor/m03"]), 5)
    await catalog.stop()


async def test_an_answer_about_a_model_that_changed_meanwhile_is_not_kept(fal, catalog):
    await built(catalog)
    fal.hold["typical"] = asyncio.Event()
    waiting = asyncio.create_task(catalog.typical(IMAGE, KEY))
    while not fal.asked("typical"):
        await asyncio.sleep(0)
    fal.models[IMAGE][1] = "2026-12-24"
    fal.hold["details"] = asyncio.Event()
    await catalog.refresh(KEY)
    fal.hold["typical"].set()
    assert await waiting == "0.003333" and catalog.get(IMAGE).typical is None
    fal.hold["details"].set()
    await settle(catalog)


async def test_only_fals_own_answer_renews_what_is_known_about_estimates(fal, catalog):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    await built(catalog)
    image, sources = catalog.get(IMAGE), Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    almost = image.no_estimate_at = image.no_estimate_at - fal_catalog.ESTIMATOR_TTL + 60
    fal.calls.clear()
    assert (await sources.fal_price(IMAGE, {}, prompt="a fox", fresh=True))["total"] == "0.05"
    assert fal.asked("estimate") == [] and image.no_estimate_at == almost
    # So a model in daily use is still asked about again after a week.
    image.no_estimate_at -= 120
    fal.estimates[IMAGE] = "0.70"
    assert (await sources.fal_price(IMAGE, {}, prompt="a fox", fresh=True))["total"] == "0.7"
    assert fal.asked("estimate") == [IMAGE] and catalog.supports_estimate(IMAGE)
    # The price stored so far came from the base rate, so it is read again.
    assert image.price is None
    await built(catalog)
    assert image.price["total"] == "0.7"


@pytest.mark.parametrize("event", ["forced schema", "new revision", "restart", "retired and listed again", "another key"])
async def test_a_model_fal_estimated_once_never_gets_its_base_rate_back(fal, catalog, monkeypatch, event):
    from app.core import fal_credential
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    async def relist():
        catalog._last_refresh = 0
        await built(catalog)

    fal.rates[VIDEO] = ("0.06", "videos")
    await built(catalog)
    assert catalog.get(VIDEO).price["total"] == "0.84"
    del fal.estimates[VIDEO]  # from now on fal answers not_supported
    if event == "forced schema":
        await fal_schema.schema_service.get_schema(VIDEO, KEY, force=True)
    elif event == "new revision":
        fal.models[VIDEO][1] = "2026-12-24"
        await relist()
    elif event == "retired and listed again":
        entry = fal.models.pop(VIDEO)
        await relist()
        assert catalog.get(VIDEO) is None
        fal.models[VIDEO] = entry
        await relist()
    elif event == "another key":
        monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    await settle(catalog)
    if event == "restart":
        restart(catalog)
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    price = await sources.fal_price(VIDEO, {}, prompt="a fox", fresh=True)
    assert price["total"] is None and price["rate"]["amount"] == "0.06"
    await settle(catalog)
    [row] = (await sources.fal_page("video"))[0]
    assert row.price["total"] != "0.06"


@pytest.mark.parametrize("held,known", [("estimate", None), ("rates", None), ("rates", False)])
async def test_support_learned_while_a_run_is_priced_rules_out_its_base_rate(fal, catalog, held, known):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    del fal.estimates[VIDEO]  # to this run fal answers not_supported
    fal.rates[VIDEO] = ("0.06", "videos")
    await built(catalog)
    if known is None:
        catalog.get(VIDEO).no_estimate_at = 0
    assert catalog.supports_estimate(VIDEO) is known
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    fal.calls.clear()
    fal.hold[held] = asyncio.Event()
    pricing = asyncio.create_task(sources.fal_price(VIDEO, {}, prompt="a fox", fresh=True))
    while not fal.asked(held):
        await asyncio.sleep(0)
    catalog.learn(VIDEO, catalog.get(VIDEO).updated_at, True)  # the catalog's own estimate came back: $0.84
    fal.hold.pop(held).set()
    price = await pricing
    assert price["total"] is None and price["status"] == "unknown", "a run at $0.06 would need no approval"


async def test_support_is_kept_from_any_key_and_from_an_answer_that_came_too_late(fal, catalog):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    fal.estimates = {}
    await built(catalog)
    assert catalog.supports_estimate(VIDEO) is False
    catalog.get(VIDEO).no_estimate_at = 0
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=False), local_only=True)

    async def another_key():
        return "other-key"
    sources.fal_key = another_key
    fal.estimates[VIDEO], fal.hold["estimate"] = "0.84", asyncio.Event()
    fal.calls.clear()
    asking = asyncio.create_task(sources.fal_price(VIDEO, {}, prompt="a fox", fresh=True))
    while not fal.asked("estimate"):
        await asyncio.sleep(0)
    fal.models[VIDEO][1] = "2026-12-24"
    await catalog.refresh()
    fal.hold["estimate"].set()
    assert (await asking)["total"] == "0.84"
    assert catalog.supports_estimate(VIDEO) and catalog.get(VIDEO).price is None


async def test_a_new_key_never_shows_the_old_ones_prices_while_the_listing_cannot_be_read(fal, catalog, monkeypatch):
    from types import SimpleNamespace

    from app.api.catalog import list_models
    from app.core import fal_credential

    async def shown():
        request = SimpleNamespace(state=SimpleNamespace())
        reply = await list_models(request, q=None, category=None, tool_type=None, output_type=None)
        return {m["endpoint_id"]: (m.get("price") or {}).get("total") for m in reply["models"]}

    await built(catalog)
    assert (await shown())[VIDEO] == "0.84"
    catalog._last_refresh = 0
    await catalog._save()
    restart(catalog)
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "other-key")
    fal.fail = dict.fromkeys(("listing", "rates", "estimate"), httpx.Response(503))
    for _ in range(3):  # the refresh starts, fails, and is not repeated yet
        assert set((await shown()).values()) == {None}
        await asyncio.wait([catalog._refresh_task])
    await catalog.stop()
    restart(catalog)
    assert catalog.get(VIDEO).price is None and set((await shown()).values()) == {None}
    # With no key at all there is no account to show prices for.
    catalog.get(VIDEO).price = {"status": "estimated", "total": "0.84"}
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: None)
    assert set((await shown()).values()) == {None}


async def test_a_quote_never_becomes_the_default_price_and_a_failed_one_is_read_again_soon(fal, catalog, monkeypatch):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    down = True

    async def by_length(items, api_key, *, retry=False):
        if down and not retry:
            return [{"status": "unavailable", "error": {"type": "estimate_unavailable"}, "cost_total": None}] * len(items)
        return [{"status": "complete", "error": None, "cost_total": str(len(body["prompt"]) / 100), "per_request": {
            "confidence": "exact", "components": [{"metric": "characters"}]}} for _, body in items]
    monkeypatch.setattr(fal_pricing, "estimate", by_length)
    await built(catalog)
    image = catalog.get(IMAGE)
    assert image.price["reason"] == "pricing_request_failed"
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    assert (await sources.fal_price(IMAGE, {}, prompt="x" * 50, fresh=True))["total"] == "0.5"
    assert (image.price or {}).get("total") is None
    down = False
    [row] = await sources.local_catalog("image", source="fal", prompt="x" * 250)
    assert row.price["total"] == "2.5" and image.price["reason"] == "needs_prompt"
    # Without a suggestion asking, the next look at the catalog reads it again.
    image.price, image.price_at = fal_pricing.unknown("pricing_request_failed"), time.time()
    await built(catalog)
    assert image.price["reason"] == "pricing_request_failed"
    image.price_at -= fal_catalog.FAILED_PRICE_TTL + 1
    await built(catalog)
    assert image.price["reason"] == "needs_prompt"


async def test_a_stored_price_keeps_the_least_either_estimate_named(fal, catalog):
    fal.models[VIDEO][2] = openapi(VIDEO, {"prompt": {"type": "string"}, "duration": {
        "type": "string", "enum": ["auto", "5", "10"], "default": "auto", "description": "Duration in seconds"}})
    part = {"status": "partial", "error": None, "cost_total": "4.23", "per_request": None}
    none = {"status": "unavailable", "cost_total": None, "per_request": None}
    for second in ("quantity_unavailable", "not_supported"):
        fal.scripted = {VIDEO: [part, {**none, "error": {"type": second, "errors": []}}]}
        await built(catalog)
        price = catalog.get(VIDEO).price
        assert price["total"] is None and price["at_least"] == "4.23" and catalog.supports_estimate(VIDEO)
        assert price["rate"] == {"amount": "0.06", "unit": "seconds"}
        catalog.get(VIDEO).price_at = 0
        await catalog._save()
        restart(catalog)


async def test_another_keys_user_sees_the_rate_not_a_total_too_low(fal, catalog):
    from app.core.generation_resolver import RunContext
    from app.services import generation_sources

    fal.rates[VIDEO] = ("0.06", "videos")
    await built(catalog)
    sources = generation_sources.Sources(None, RunContext(session_id="s", unattended=False, owner=False), local_only=True)

    async def another_key():
        return "other-key"
    sources.fal_key = another_key
    page = (await sources.fal_page("video"))[0][0].price
    listed = (await sources.local_catalog("video", source="fal"))[0].price
    for price in (page, listed):
        assert price["total"] is None and price["reason"] == "not_quoted" and price["rate"]["amount"] == "0.06"
    # fal cannot estimate this one, so its rate is its price for everyone.
    assert (await sources.fal_page("image"))[0][0].price["total"] == "0.05"
    assert (await sources.local_catalog("image", source="fal"))[0].price["total"] == "0.05"


async def test_a_suggested_model_billed_by_its_text_is_priced_for_the_real_prompt(fal, catalog, monkeypatch):
    from app.core.generation_resolver import RunContext
    from app.services.generation_sources import Sources

    async def by_length(items, api_key, *, retry=False):
        return [{"status": "complete", "error": None, "cost_total": str(len(body["prompt"]) / 100), "per_request": {
            "confidence": "exact", "components": [{"metric": "characters"}]}} for _, body in items]
    monkeypatch.setattr(fal_pricing, "estimate", by_length)
    await built(catalog)
    assert catalog.get(IMAGE).price["reason"] == "needs_prompt"
    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    [row] = await sources.local_catalog("image", source="fal", prompt="x" * 250)
    assert row.price["total"] == "2.5"
    [row] = await sources.local_catalog("image", source="fal", prompt="x" * 50)
    assert row.price["total"] == "0.5" and catalog.get(IMAGE).price["reason"] == "needs_prompt"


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


# Published inputs as fal really has them, trimmed, in fal's order (not by name).
URL, TEXT = {"type": "string", "format": "uri"}, {"type": "string"}
LISTED = {
    "video": [
        ("veed/fabric-1.0/text", {"text": TEXT, "image_url": URL, "resolution": {"type": "string", "enum": ["720p", "480p"]}},
         ("image_url", "text", "resolution"), "This model needs an image (image_url), which generateVideo does not send. "
         "Ask for it in a chat to run it with runFalModel."),
        ("veed/avatars/text-to-video", {"text": TEXT, "avatar_id": {"type": "string", "enum": ["emily", "marcus"]}}, ("avatar_id", "text"), ["avatar_id"]),
        ("fal-ai/kling-video/v1/standard/effects", {"effect_scene": {"type": "string", "enum": ["hug", "kiss"]}}, ("effect_scene",),
         "This model takes no text, and generateVideo always sends the prompt. "
         "Ask for it in a chat to run it with runFalModel."),
        ("vendor/zebra", {"prompt": TEXT, "duration": {"type": "string", "default": "5"}}, ("prompt",), []),
        ("vendor/apple", {"prompt": TEXT}, ("prompt",), [])],
    "audio": [
        ("async/tts-pro/v1.0", {"transcript": TEXT, "voice": {"type": "object", "properties": {"name": {"type": "string", "enum": ["Max", "Cleo"]}}}},
         ("transcript", "voice"), ["voice"]),
        ("fal-ai/heygen/tts", {"prompt": TEXT, "voice": {"type": "object", "properties": {"id": TEXT, "speed": {"type": "number"}}}},
         ("prompt", "voice"), "This model needs voice, which generateAudio does not send. "
         "Ask for it in a chat to run it with runFalModel."),
        ("cassetteai/music-generator", {"prompt": TEXT, "duration": {"type": "integer", "minimum": 10, "maximum": 180}}, ("prompt", "duration"), ["duration"]),
        # Only the type decides whether the card can take it, never whether some sample value fits.
        ("vendor/dub", {"prompt": TEXT, "language_code": {"type": "string", "minLength": 2, "maxLength": 2}}, ("prompt", "language_code"),
         ["language_code"]),
        ("fal-ai/minimax-music/v2", {"prompt": {**TEXT, "minLength": 10, "maxLength": 300}, "lyrics_prompt": {**TEXT, "minLength": 10, "maxLength": 3000}},
         ("prompt", "lyrics_prompt"), ["lyrics_prompt"]),
        ("vendor/speech", {"text": TEXT, "voice": {"type": "object", "properties": {"id": {"type": "string", "default": "a"}}}}, ("text", "voice"), [])]}


@pytest.mark.parametrize("kind,category", [("video", "text-to-video"), ("audio", "text-to-audio")])
async def test_only_models_the_tool_can_run_are_suggested_in_fals_order(fal, catalog, monkeypatch, kind, category):
    """The rule that refuses a run decides what a card suggests and what the picker lets one pick."""
    from app.core import generation_operations as ops
    from app.core.generation_resolver import Candidate, RunContext
    from app.services.generation_sources import Sources

    cases = LISTED[kind]
    fal.models = {e: [category, "2026-12-01", openapi(e, fields, required)] for e, fields, required, _ in cases}
    fal.rates, fal.estimates = {}, {e: "0.01" for e in fal.models}
    await built(catalog)
    restart(catalog)
    # A changed model keeps its place, and a new one gets fal's.
    fal.models = {"vendor/newest": [category, "2026-12-24", openapi("vendor/newest", {"prompt": TEXT})], **fal.models}
    fal.models[cases[-1][0]][1] = "2026-12-24"
    fal.estimates["vendor/newest"] = "0.01"
    catalog._last_refresh = 0
    await built(catalog)
    restart(catalog)

    sources = Sources(None, RunContext(session_id="s", unattended=False, owner=True), local_only=True)
    runs = ["vendor/newest"] + [e for e, _, _, asks in cases if asks == []]
    assert [c.model for c in await sources.local_catalog(kind, source="fal", limit=4)] == runs
    rows, _, _ = await sources.fal_page(kind)
    assert [r.model for r in rows] == ["vendor/newest", *(e for e, *_ in cases)]
    op = ops.resolve(kind, None)
    for row, (endpoint, _, _, asks) in zip(rows[1:], cases):
        assert (row.available, row.reason) == ((True, None) if isinstance(asks, list) else (False, asks)), endpoint
        assert not row.available or ops.card_asks(op, row.schema) == asks
        # What the picker offers, the run accepts, with what the card asked for.
        given = {name: {"avatar_id": "emily", "duration": 30, "voice": {"name": "Cleo"}, "language_code": "en",
                        "lyrics_prompt": "[verse] a fox runs home"}[name] for name in asks} if row.available else {}
        attempt = sources.prepare(Candidate("fal", "fal-ai", row.worker, endpoint, kind, False), {**row.options, **given}, "a small red fox")
        if row.available:
            assert (await attempt).price["total"] == "0.01"
            if "language_code" in given:  # its value is checked when it is quoted, in words that name the rule
                with pytest.raises(ValueError, match="language_code takes at most 2 characters"):
                    await sources.prepare(Candidate("fal", "fal-ai", row.worker, endpoint, kind, False),
                                          {**row.options, "language_code": "english"}, "a small red fox")
        else:
            with pytest.raises(ValueError, match="voice|image_url|text"):
                await attempt
