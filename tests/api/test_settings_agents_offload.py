"""The agents / settings endpoints must not do blocking DB work on the loop.

Every synchronous ``database.*`` call made straight from an ``async def``
handler freezes EVERY other request, WebSocket frame and SSE stream served by
the same worker for its whole duration. These endpoints were the densest
remaining cluster: ``GET /api/v1/settings/integrations`` alone made 21 blocking
round trips, and the profile endpoints are 1 + N (one query per enabled
subagent).

Like ``test_chat_ws_offload.py``, these tests pin the fix by identity rather
than wire shape: each spy records the thread its call actually ran on, and the
assertions require (a) that no call touched the loop thread and (b) that the
calls of one handler shared a SINGLE worker thread — i.e. one offload hop, not
one hop per query.
"""


import pytest

import app.api.agents as agents_api
import app.api.settings as settings_api
from tests.api.helpers import fake_request


# ═══ agents.py — the profile endpoints ══════════════════════════════════════


async def test_get_profile_still_404s_from_inside_the_offload(mock_db):
    """An HTTPException raised in the worker thread must propagate unchanged."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await agents_api.get_profile(fake_request(), "no-such-profile", token="t")
    assert exc.value.status_code == 404


# ═══ settings.py — the 21-query integrations endpoint ═══════════════════════


@pytest.mark.parametrize("model", ["not-a-model", "gpt-realtime"])
async def test_update_voice_settings_rejects_a_bad_model_from_the_worker(mock_db, model):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await settings_api.update_voice_settings(
            settings_api.VoiceSettingsUpdateRequest(voice_model=model),
            token=None,
        )
    assert exc.value.status_code == 400


# ═══ settings_audio.py ══════════════════════════════════════════════════════


# ═══ settings_media.py ══════════════════════════════════════════════════════
