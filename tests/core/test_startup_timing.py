"""Performance receipts must be driven by the real query producer, not fixtures alone."""
import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock

import pytest



@pytest.mark.asyncio
async def test_query_producer_reports_only_reached_stages(tmp_path, caplog):
    from app.core import query_engine as qe
    from app.core.provider.events import ResultMessage
    from tests.core.engine_harness import collect
    from tests.core.query_engine_flow_harness import engine_patches, fresh_adapter

    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        adapter = fresh_adapter([ResultMessage(subtype="success")])
        engine_patches(stack, cwd=str(tmp_path), adapter=adapter)
        await collect(qe._stream_to_websocket_impl("private prompt marker", "timing-session", "claude-code"))
    records = [r.getMessage() for r in caplog.records if r.name == "app.core.startup_timing"]
    assert [r.split("stage=")[1].split()[0] for r in records] == [
        "options_built", "adapter_ready", "submitted", "first_event",
    ]
    assert all("private prompt marker" not in r for r in records)
    adapter.send_query.assert_awaited_once()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.core.startup_timing"), ExitStack() as stack:
        adapter = fresh_adapter([])
        adapter.send_query = AsyncMock(side_effect=RuntimeError("send failed"))
        engine_patches(stack, cwd=str(tmp_path), adapter=adapter)
        await collect(qe._stream_to_websocket_impl("hi", "timing-session", "claude-code"))
    records = [r.getMessage() for r in caplog.records if r.name == "app.core.startup_timing"]
    assert [r.split("stage=")[1].split()[0] for r in records] == ["options_built", "adapter_ready"]
