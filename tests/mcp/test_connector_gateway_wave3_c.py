"""Tests for the wave-3c action-gateway conversions: Spotify, Hue.

Covers catalog integrity and legacy-id preservation, the gateway's global
registration mode for these non-messaging connectors, and handler sampling
for each platform against faked httpx clients — no network, no MCP
transport, no real Spotify/Hue API calls.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.connectors import hue_actions, spotify_actions
from app.core.connectors.hue import HueConnector
from app.core.connectors.spotify import SpotifyConnector
from app.mcp.connector_gateway_sdk import build_gateway_tools
from tests.mcp.tool_helpers import tool_result_json


def _resp(status=200, body=None, content=b"x"):
    r = MagicMock()
    r.status_code = status
    r.json = MagicMock(return_value=body if body is not None else {})
    r.content = content
    return r


# ---------------------------------------------------------------------------
# Catalog integrity
# ---------------------------------------------------------------------------

class TestCatalogs:
    @pytest.mark.parametrize("mod,cls,legacy_ids", [
        (spotify_actions, SpotifyConnector, {
            "play", "pause", "play_track", "skip_next", "skip_previous",
            "set_volume", "get_now_playing", "search_tracks",
        }),
        (hue_actions, HueConnector, {"set_light", "turn_on", "turn_off", "list_lights"}),
    ])
    def test_catalog_integrity(self, mod, cls, legacy_ids):
        catalog = cls.ACTIONS
        ids = [a.id for a in catalog]
        assert mod.missing_handlers() == []
        assert len(ids) == len(set(ids))
        assert legacy_ids <= set(ids)  # automations keep working
        for a in catalog:
            assert a.risk in ("safe", "write", "destructive"), a.id
            assert a.input_schema.get("type") == "object", a.id
        assert cls.SUPPORTS_ACTION_GATEWAY is True
        assert cls.TOOLS == []


# ---------------------------------------------------------------------------
# Spotify
# ---------------------------------------------------------------------------

def make_spotify(config=None):
    conn = SpotifyConnector(
        connector_id="c1",
        connector_type="spotify",
        config=config or {"client_id": "i", "client_secret": "s", "refresh_token": "r"},
        on_incoming_message=AsyncMock(),
        on_permission_response=AsyncMock(),
    )
    conn._http_client = MagicMock()  # truthy — real calls go through mocked helpers
    conn._api_get = AsyncMock(return_value=_resp())
    conn._api_put = AsyncMock(return_value=_resp())
    conn._api_post = AsyncMock(return_value=_resp())
    return conn


class TestSpotifyHandlers:


    @pytest.mark.asyncio
    async def test_play_with_query_searches_and_plays(self):
        conn = make_spotify()
        conn._api_get = AsyncMock(return_value=_resp(body={
            "tracks": {"items": [{
                "uri": "spotify:track:abc", "name": "Found Song",
                "artists": [{"name": "Someone"}],
            }]},
        }))
        res = await conn.execute_action("play", {"query": "some song"}, context={})
        assert res["success"] is True
        assert res["track_uri"] == "spotify:track:abc"
        conn._api_put.assert_awaited_once()


    @pytest.mark.asyncio
    async def test_set_volume_clamps_and_validates(self):
        conn = make_spotify()
        res = await conn.execute_action("set_volume", {"volume_percent": 500}, context={})
        assert res["success"] is True
        assert res["volume_percent"] == 100
        conn._api_put.assert_awaited_once_with("/me/player/volume?volume_percent=100")

        conn2 = make_spotify()
        res2 = await conn2.execute_action("set_volume", {}, context={})
        assert res2["success"] is False


    @pytest.mark.asyncio
    async def test_category_gating(self):
        conn = make_spotify(config={
            "client_id": "i", "client_secret": "s", "refresh_token": "r",
            "enabled_action_categories": ["playback"],
        })
        avail = await conn.get_action_availability()
        assert avail["play"][0] is True
        ok, reason = avail["list_devices"]
        assert ok is False and "disabled" in reason


# ---------------------------------------------------------------------------
# Hue
# ---------------------------------------------------------------------------

def make_hue(config=None):
    conn = HueConnector(
        connector_id="c1",
        connector_type="hue",
        config=config or {"bridge_ip": "10.0.0.5", "api_key": "k"},
        on_incoming_message=AsyncMock(),
        on_permission_response=AsyncMock(),
    )
    conn._http_client = MagicMock()  # truthy — real calls go through mocked helpers
    conn._lights = {"1": "Kitchen", "2": "Bedroom"}
    conn._api_get = AsyncMock(return_value=_resp())
    conn._api_put = AsyncMock(return_value=_resp())
    return conn


class TestHueHandlers:
    @pytest.mark.asyncio
    async def test_set_light_builds_state(self):
        conn = make_hue()
        res = await conn.execute_action(
            "set_light", {"light_id": "1", "on": True, "brightness": 200}, context={},
        )
        assert res["success"] is True
        conn._api_put.assert_awaited_once_with("/lights/1/state", {"on": True, "bri": 200})


    @pytest.mark.asyncio
    async def test_turn_on_resolves_light_by_name(self):
        conn = make_hue()
        res = await conn.execute_action("turn_on", {"light_id": "kitchen"}, context={})
        assert res["success"] is True
        assert res["light_id"] == "1"
        conn._api_put.assert_awaited_once_with("/lights/1/state", {"on": True})


    @pytest.mark.asyncio
    async def test_bridge_error_status_surfaces(self):
        conn = make_hue()
        conn._api_put = AsyncMock(return_value=_resp(status=403))
        res = await conn.execute_action("turn_on", {"light_id": "1"}, context={})
        assert res["success"] is False
        assert "403" in res["error"]


    @pytest.mark.asyncio
    async def test_category_gating(self):
        conn = make_hue(config={
            "bridge_ip": "10.0.0.5", "api_key": "k",
            "enabled_action_categories": ["discovery"],
        })
        avail = await conn.get_action_availability()
        assert avail["list_lights"][0] is True
        ok, reason = avail["turn_on"]
        assert ok is False and "disabled" in reason


# ---------------------------------------------------------------------------
# Gateway registration — global mode (non-messaging connectors)
# ---------------------------------------------------------------------------

def _patched_db():
    return patch.multiple(
        "app.db.database",
        get_connector_sessions_for_ai_session=MagicMock(return_value=[]),
        get_connector=MagicMock(return_value=None),
    )


class TestRegistration:
    def test_spotify_and_hue_register_globally(self):
        sp = make_spotify()
        hu = make_hue()

        def fake_running(ctype=None):
            pairs = [("sp1", sp), ("hu1", hu)]
            if ctype is None:
                return pairs
            return [(cid, c) for cid, c in pairs if c.connector_type == ctype]

        with _patched_db(), patch(
            "app.core.connectors.manager.connector_manager.get_running_connectors",
            side_effect=fake_running,
        ):
            tools = build_gateway_tools("ai-1")
        assert {t.name for t in tools} == {
            "spotify_actions", "spotify_invoke",
            "hue_actions", "hue_invoke",
        }

    @pytest.mark.asyncio
    async def test_global_invoke_dispatches_to_first_running_instance(self):
        sp = make_spotify()

        def fake_running(ctype=None):
            return [("sp1", sp)] if ctype in (None, "spotify") else []

        with _patched_db(), patch(
            "app.core.connectors.manager.connector_manager.get_running_connectors",
            side_effect=fake_running,
        ):
            tools = {t.name: t.handler for t in build_gateway_tools("ai-1")}
            res = tool_result_json(await tools["spotify_invoke"]({
                "action": "pause", "params": {},
            }))
        assert res["success"] is True
        sp._api_put.assert_awaited_once_with("/me/player/pause")
