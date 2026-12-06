"""Folder request suggestions are editable hints, never authorization."""
import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import vault_files
from app.core.provider.sdk_tool_records import recorded_sdk_server_tools
from app.mcp import vault_sdk
from tests.core import test_vault_access, test_vault_access_feedback

broker = test_vault_access.broker
client = test_vault_access_feedback.client


@pytest.mark.asyncio
async def test_sdk_suggestion_reaches_card_and_only_private_submission_opens_folder(client, broker, monkeypatch, tmp_path):
    from app.api import vault as api
    monkeypatch.setattr(api, "checked", AsyncMock(return_value=None))
    monkeypatch.setattr(vault_sdk, "broker", broker)
    monkeypatch.setattr(vault_files, "available", lambda: True)
    monkeypatch.setattr(broker, "_notify", lambda *args, **kwargs: None)
    # A portable descriptor stub: real folder confinement has platform tests.
    descriptor_target = tmp_path / "descriptor"
    descriptor_target.touch()
    opened = Mock(side_effect=lambda path: os.open(descriptor_target, os.O_RDONLY))
    monkeypatch.setattr(vault_files, "open_root", opened)
    tools = {t.name: t for t in recorded_sdk_server_tools(vault_sdk.create_vault_server("chat"))}
    tool = tools["RequestChatAccess"]
    assert "suggested_path" in tool.input_schema["properties"]
    assert "suggested_path" not in tool.input_schema["required"]
    requested = asyncio.create_task(tool.handler({
        "kind": "folder", "purpose": "Test isolated folder", "suggested_path": "/workspace/proposed",
    }))
    try:
        async with asyncio.timeout(3):
            while not broker.requests:
                await asyncio.sleep(0)
        snapshot = (await client.get("/api/v1/vault/sessions/chat")).json()
        pending = snapshot["requests"][0]
        assert pending["suggested_path"] == "/workspace/proposed"
        assert not requested.done() and not broker.grants
        opened.assert_not_called()
        endpoint = f"/api/v1/vault/sessions/chat/requests/{pending['id']}"
        response = await client.post(endpoint, json={"connection": {
            "kind": "folder", "label": "Test", "path": "/workspace/private-choice",
        }})
        assert response.status_code == 200
        opened.assert_called_once_with("/workspace/private-choice")
        result = await requested
        handle = json.loads(result["content"][0]["text"])
        assert set(handle) == {"id", "kind", "expires_at", "writable"}
        assert handle["writable"] is False
        assert "/workspace" not in json.dumps(result)
        assert "/workspace" not in json.dumps(await broker.resources("chat"))
        broker.revoke("chat", handle["id"])
    finally:
        requested.cancel()
        await asyncio.gather(requested, return_exceptions=True)
