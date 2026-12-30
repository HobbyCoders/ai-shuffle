"""Tabs left in the shared browser by ended runtimes are closed, and no others."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import browser_runtime as runtime
from app.core import native_chrome as chrome


@pytest.fixture
def browser(monkeypatch):
    """A Chromium that answers CDP: ``pages`` maps target ids to their info."""
    fake = SimpleNamespace(pages={}, log=[])

    def page(target, url="https://example.test/", opener=None):
        fake.pages[target] = {"targetId": target, "type": "page", "url": url,
                              **({"openerId": opener} if opener else {})}

    async def command(url, method, params):
        if method == "Target.getTargets":
            return {"targetInfos": [*fake.pages.values(),
                                    {"targetId": "worker", "type": "shared_worker", "url": ""}]}
        fake.log.append((method, params.get("targetId") or params.get("url")))
        if method == "Target.createTarget":
            page("blank", params["url"])
            return {"targetId": "blank"}
        assert method == "Target.closeTarget"
        del fake.pages[params["targetId"]]
        return {"success": True}

    fake.page = page
    monkeypatch.setattr(chrome, "cdp_get", AsyncMock(return_value={"webSocketDebuggerUrl": "ws://127.0.0.1/x"}))
    monkeypatch.setattr(chrome, "_cdp_command", command)
    return fake


@pytest.mark.asyncio
async def test_only_pages_of_ended_runtimes_are_closed(browser):
    browser.page("anchor", "about:blank")
    browser.page("someone-elses", "about:blank#ais-another-instance")
    browser.page("live-tab")
    browser.page("live-new", "about:blank#ais-live")
    browser.page("live-popup", opener="live-tab")
    browser.page("dead-tab")
    browser.page("dead-new", "about:blank#ais-dead")  # killed before it could be recorded
    browser.page("dead-popup", opener="dead-tab")
    browser.page("dead-popup-popup", opener="dead-popup")
    records = {"dead": {"dead-tab", "long-gone"}, "live": {"live-tab"}, "finished": {"closed-before"}}

    done = await chrome.close_abandoned_pages(records, {"live"})

    assert set(browser.pages) == {"anchor", "someone-elses", "live-tab", "live-new", "live-popup"}
    # An opener's close hides who opened a popup, so the popups go first.
    closed = [target for _, target in browser.log]
    assert closed.index("dead-popup-popup") < closed.index("dead-popup") < closed.index("dead-tab")
    # "dead" keeps its record until a later pass sees its pages gone.
    assert done == {"finished"}
    assert await chrome.close_abandoned_pages(records, {"live"}) == {"dead", "finished"}


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [set(), {"live"}])
async def test_a_page_no_runtime_owns_always_remains(browser, live):
    """Chromium exits with its last page; a running chat's own page will close too."""
    browser.page("dead-tab")
    if live:
        browser.page("live-tab")
    await chrome.close_abandoned_pages({"dead": {"dead-tab"}, "live": {"live-tab"}}, live)
    assert browser.log == [("Target.createTarget", "about:blank"), ("Target.closeTarget", "dead-tab")]


@pytest.mark.asyncio
async def test_nothing_is_forgotten_while_the_browser_does_not_answer(browser, monkeypatch):
    monkeypatch.setattr(chrome, "cdp_get", AsyncMock(return_value=None))
    assert await chrome.close_abandoned_pages({"dead": {"tab"}}, set()) == set()


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_pages_dir", lambda: tmp_path / "browser-pages")
    monkeypatch.setattr(runtime, "_runtimes", {})
    monkeypatch.setattr(runtime, "_reclaimer", None)
    monkeypatch.setattr(runtime, "RECLAIM_DELAYS", (0, 0, 0))
    return tmp_path / "browser-pages"


@pytest.mark.asyncio
async def test_reclaim_retries_until_the_pages_are_gone(browser, records, monkeypatch):
    browser.page("anchor", "about:blank")
    for runtime_id, target in (("dead", "dead-tab"), ("live", "live-tab")):
        with open(runtime._open_record(runtime_id), "a") as record:
            record.write(target + "\n")
        browser.page(target)
    runtime._runtimes["chat"] = SimpleNamespace(runtime_id="live")
    answers = [None, {"webSocketDebuggerUrl": "ws://127.0.0.1/x"}]
    monkeypatch.setattr(chrome, "cdp_get", AsyncMock(side_effect=lambda path: answers.pop(0) if len(answers) > 1 else answers[0]))

    runtime.reclaim_pages()
    await runtime._reclaimer

    assert set(browser.pages) == {"anchor", "live-tab"}
    assert [path.name for path in records.iterdir()] == ["live"]


@pytest.mark.asyncio
async def test_reclaim_does_not_touch_the_browser_without_leftovers(browser, records):
    runtime.reclaim_pages()
    await runtime._reclaimer
    chrome.cdp_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_runtime_is_on_record_before_its_process_starts(records, monkeypatch):
    seen = {}

    class Client:
        def __init__(self, name, config):
            seen["file"] = config["env"]["_AIS_BROWSER_PAGES_FILE"]
            seen["runtime"] = config["env"]["_AIS_BROWSER_RUNTIME_ID"]

        async def start(self):
            seen["exists"] = (records / seen["runtime"]).is_file()
            raise ConnectionError("fixture")

        async def aclose(self):
            pass

    reclaim = AsyncMock(return_value=set())
    monkeypatch.setattr(chrome, "close_abandoned_pages", reclaim)
    monkeypatch.setattr(chrome, "ensure_started", AsyncMock())
    monkeypatch.setattr(runtime, "RawMcpClient", Client)
    monkeypatch.setattr(runtime, "resolve_config", lambda sid: {})
    with pytest.raises(runtime.RuntimeUnavailable):
        await runtime.start("chat")
    assert seen["exists"] and seen["file"] == str(records / seen["runtime"])
    # Ending it, here by a failed start, looks for what it left behind.
    await runtime._reclaimer
    assert reclaim.await_args_list[0].args == ({seen["runtime"]: set()}, set())


@pytest.mark.asyncio
async def test_app_start_looks_for_pages_of_the_previous_run(records, monkeypatch):
    from app.core import startup

    reclaim = AsyncMock(return_value={"before-restart"})
    monkeypatch.setattr(chrome, "close_abandoned_pages", reclaim)
    monkeypatch.setattr(startup.settings, "start_chrome", True)
    runtime._open_record("before-restart")
    startup._check_browser_mcp_prereqs()
    await runtime._reclaimer
    assert not list(records.iterdir())
