"""A chat's checkout lives on its owner: two workers, real signed control.

The viewer forwards Git reads to the owner. When the owner has no checkout for
the chat yet, it answers a typed, expected state with its own name, not an
error: absent (prepared on the next turn) or still being prepared.
"""

import httpx

from app.api import git_helpers, git_owner
from app.core.config import settings
from app.db import database, git_ops, projects_v2
from app.db import network as store
from app.network import catalog, control, engine
from tests.core.network.harness import converge, join
from tests.core.network.test_transport import ServedBy


async def test_owner_answers_typed_checkout_states_with_its_name(workers, monkeypatch, tmp_path):
    from app.core import config

    a, b = workers("checkout-owner"), workers("checkout-viewer")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)
    with a.active():
        engine.create_network("Home", device_name="Owner box")
    join(a, b)
    with a.active():
        project = projects_v2.upsert_project("https://github.com/example/remote-checkout.git")
        database.create_session(session_id="remote-chat", profile_id="default", title="Remote",
                                project_id=None, project_v2_id=project["id"])
        with store.get_db() as conn:
            conn.cursor().execute("UPDATE sessions SET branch=%s WHERE id=%s", ("feature/away", "remote-chat"))
        catalog.publish_owned()
    converge([a, b])
    body = {"action": "get_git_status", "session_id": "remote-chat",
            "params": {"project_id": project["id"], "session_id": "remote-chat", "worktree_id": None}}

    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        git_helpers.invalidate_working_dir_cache()
        absent = await control.call(a.device_id, "session-git", body)
    assert absent["status"] == 409
    assert absent["detail"]["error_code"] == git_helpers.CHECKOUT_ABSENT
    assert absent["detail"]["worker_name"] == "Owner box"
    assert "lives on Owner box" in absent["detail"]["error"]
    assert "next time the chat runs" in absent["detail"]["error"]
    assert isinstance(absent["owner_ms"], float)  # The owner names its own time.

    with a.active():
        git_ops.insert_op(settings.effective_instance_id, "ensure_worktree", project_v2_id=project["id"],
                          params={"branch": "feature/away", "session_id": "remote-chat"})
    with b.active():
        git_helpers.invalidate_working_dir_cache()
        preparing = await control.call(a.device_id, "session-git", body)
        assert preparing["status"] == 409
        assert preparing["detail"]["error_code"] == git_helpers.CHECKOUT_PREPARING
        assert preparing["detail"]["worker_name"] == "Owner box"
        # The viewer keeps the owner's typed state as it is.
        state = git_owner._checkout_state(preparing["status"], preparing["detail"], a.device_id)
        assert state["error_code"] == git_helpers.CHECKOUT_PREPARING and state["worker_name"] == "Owner box"
        # An owner from before typed states: the viewer still maps both shapes,
        # naming the owner from its own directory.
        legacy_absent = git_owner._checkout_state(
            409, "This session's checkout is not available on this device. Resume it here to prepare "
                 "its local checkout, or restore the missing checkout before retrying.", a.device_id)
        assert legacy_absent["error_code"] == git_helpers.CHECKOUT_ABSENT
        assert legacy_absent["worker_name"] == "Owner box"
        legacy_preparing = git_owner._checkout_state(
            409, {"error_code": "checkout_preparing",
                  "error": "This session's checkout is still being set up on this device."}, a.device_id)
        assert legacy_preparing["error_code"] == git_helpers.CHECKOUT_PREPARING
        assert legacy_preparing["worker_name"] == "Owner box"
        assert git_owner._checkout_state(409, "Some other conflict", a.device_id) is None
        assert git_owner._checkout_state(503, {"error_code": "checkout_absent"}, a.device_id) is None
