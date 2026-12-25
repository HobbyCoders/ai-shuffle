"""The direct fal tools name the worker that ran them.

They bill this worker's own FAL_KEY. After a chat is handed off, the usage
summary must not pin an earlier charge on the new worker's fal balance, so each
result names the worker the way a generation choice does.
"""

import asyncio
from unittest.mock import patch

from app.core import generation_jobs


def _edit(result, device_id):
    row = {"id": "job", "session_id": "s", "chat_mode": False, "requested_by": None, "kind": "image", "spec": {"raw": True}}
    with patch("app.network.runners.self_device_id", return_value=device_id):
        return asyncio.run(generation_jobs._presentable(result, row))


def test_a_network_member_names_its_device():
    body = _edit({"success": True, "provider_used": "fal-ai"}, "dev_here")
    assert body["worker"] == "dev_here"
    assert body["provider_used"] == "fal-ai"


def test_a_result_that_already_names_a_worker_keeps_it():
    assert _edit({"success": True, "worker": "dev_other"}, "dev_here")["worker"] == "dev_other"


def test_attribution_failure_never_fails_the_call():
    with patch("app.core.generation_choices._local_worker", side_effect=RuntimeError("down")):
        body = _edit({"success": True, "provider_used": "fal-ai"}, "dev_here")
    assert body == {"success": True, "provider_used": "fal-ai"}
