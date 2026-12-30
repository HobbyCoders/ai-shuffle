"""Tabs left in the shared browser by ended runtimes are closed, and no others."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import browser_runtime as runtime
from app.core import native_chrome as chrome

DEAD, LIVE = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def browser(monkeypatch):
    """A Chromium that answers CDP: ``pages`` maps target ids to their info."""
    fake = SimpleNamespace(pages={}, log=[], stuck=set())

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
        if params["targetId"] in fake.stuck:
            raise RuntimeError("CDP command failed")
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

    for _ in range(2):  # a popup's opener waits for the popup to be gone
        await chrome.close_abandoned_pages(records, {"live"})
    assert set(browser.pages) == {"anchor", "someone-elses", "live-tab", "live-new", "live-popup"}
    # "dead" keeps its record until a later pass sees its pages gone.
    assert done == {"finished"}
    assert await chrome.close_abandoned_pages(records, {"live"}) == {"dead", "finished"}


@pytest.mark.asyncio
async def test_an_opener_stays_until_its_unrecorded_popup_is_gone(browser):
    """Chromium forgets who opened a popup once the opener closes."""
    browser.page("anchor", "about:blank")
    browser.page("dead-tab")
    browser.page("popup", opener="dead-tab")
    browser.stuck.add("popup")
    records = {"dead": {"dead-tab"}}
    assert await chrome.close_abandoned_pages(records, set()) == set()
    assert set(browser.pages) == {"anchor", "dead-tab", "popup"}
    browser.stuck.clear()
    for _ in range(2):
        assert await chrome.close_abandoned_pages(records, set()) == set()
    assert set(browser.pages) == {"anchor"}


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
    for runtime_id, target in ((DEAD, "dead-tab"), (LIVE, "live-tab")):
        with open(runtime._open_record(runtime_id), "a") as record:
            record.write(target + "\n")
        browser.page(target)
    runtime._runtimes["chat"] = SimpleNamespace(runtime_id=LIVE)
    answers = [None, {"webSocketDebuggerUrl": "ws://127.0.0.1/x"}]
    monkeypatch.setattr(chrome, "cdp_get", AsyncMock(side_effect=lambda path: answers.pop(0) if len(answers) > 1 else answers[0]))

    runtime.reclaim_pages()
    await runtime._reclaimer

    assert set(browser.pages) == {"anchor", "live-tab"}
    assert [path.name for path in records.iterdir()] == [LIVE]


@pytest.mark.asyncio
async def test_reclaim_does_not_touch_the_browser_without_leftovers(browser, records):
    runtime.reclaim_pages()
    await runtime._reclaimer
    chrome.cdp_get.assert_not_awaited()


@pytest.fixture
def failing_runtime(records, monkeypatch):
    """Runtimes whose process does not start; what each was given is noted."""
    seen = {}

    class Client:
        def __init__(self, name, config):
            seen["file"] = config["env"].get("_AIS_BROWSER_PAGES_FILE")
            seen["runtime"] = config["env"]["_AIS_BROWSER_RUNTIME_ID"]

        async def start(self):
            seen["exists"] = Path(seen["file"]).is_file() if seen["file"] else None
            raise ConnectionError("fixture")

        async def aclose(self):
            pass

    reclaim = AsyncMock(return_value=set())
    monkeypatch.setattr(chrome, "close_abandoned_pages", reclaim)
    monkeypatch.setattr(chrome, "ensure_started", AsyncMock())
    monkeypatch.setattr(runtime, "RawMcpClient", Client)
    monkeypatch.setattr(runtime, "resolve_config", lambda sid: {})
    seen["reclaim"] = reclaim
    return seen


@pytest.mark.asyncio
async def test_a_runtime_is_on_record_before_its_process_starts(records, failing_runtime):
    seen = failing_runtime
    with pytest.raises(runtime.RuntimeUnavailable):
        await runtime.start("chat")
    assert seen["exists"] and seen["file"] == str(records / seen["runtime"])
    # Ending it, here by a failed start, looks for what it left behind.
    await runtime._reclaimer
    assert seen["reclaim"].await_args_list[0].args == ({seen["runtime"]: set()}, set())


@pytest.mark.asyncio
async def test_a_runtime_on_another_browser_is_not_recorded(records, failing_runtime, monkeypatch):
    """The reclaim asks the app's own browser, which knows nothing of its tabs."""
    monkeypatch.setattr(chrome, "_cdp_port", lambda: 9400)
    for port, recorded in (("9401", False), ("9400", True)):
        monkeypatch.setattr(runtime, "resolve_config", lambda sid, port=port: {"env": {"CHROME_CDP_PORT": port}})
        with pytest.raises(runtime.RuntimeUnavailable):
            await runtime.start("chat")
        assert bool(failing_runtime["file"]) is recorded


def test_the_record_path_does_not_depend_on_the_working_folder(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(type(settings), "effective_data_dir", property(lambda self: Path("state")))
    assert runtime._open_record(DEAD) == str(tmp_path.resolve() / "state" / "browser-pages" / DEAD)


@pytest.mark.asyncio
async def test_a_runtime_whose_record_cannot_be_created_gets_none(records, failing_runtime):
    records.write_text("in the way")
    with pytest.raises(runtime.RuntimeUnavailable):
        await runtime.start("chat")
    assert failing_runtime["runtime"] and failing_runtime["file"] is None


@pytest.mark.asyncio
async def test_only_records_are_read_or_deleted(browser, records):
    browser.page("anchor", "about:blank")
    browser.page("dead-tab")
    Path(runtime._open_record(DEAD)).write_text("dead-tab\n")
    (records / "notes.txt").write_text("keep")
    (records / "33333333-3333-4333-8333-333333333333").mkdir()
    (records / LIVE).write_bytes(b"\xff\xfe\x81")  # unreadable: left alone, stops nothing
    link = records / "44444444-4444-4444-8444-444444444444"
    try:
        link.symlink_to(records / "notes.txt")
    except OSError:
        link.mkdir()  # Windows without the symlink right

    kept = {path.name for path in records.iterdir()} - {DEAD}
    runtime.reclaim_pages()
    await runtime._reclaimer
    assert set(browser.pages) == {"anchor"}
    assert {path.name for path in records.iterdir()} == kept


@pytest.mark.asyncio
async def test_app_start_looks_for_pages_of_the_previous_run(records, monkeypatch):
    from app.core import startup

    reclaim = AsyncMock(return_value={DEAD})
    monkeypatch.setattr(chrome, "close_abandoned_pages", reclaim)
    monkeypatch.setattr(startup.settings, "start_chrome", True)
    runtime._open_record(DEAD)
    startup._check_browser_mcp_prereqs()
    await runtime._reclaimer
    assert not list(records.iterdir())
