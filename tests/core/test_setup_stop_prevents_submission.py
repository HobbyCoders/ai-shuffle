"""A Stop during host setup must stop model work, not just relabel its result."""

from pathlib import Path
from unittest.mock import patch


from app.core import query_session_lifecycle as lifecycle
from app.core.provider import session_admission
from tests.core.query_engine_flow_harness import RecordingPool

SID = "sse-interrupt-lifecycle"
FAKE_CLI = Path(__file__).resolve().parents[2] / "fluid/tests/fixtures/fake_claude.py"


async def test_stop_before_pool_entry_is_owned_by_admission():
    pool = RecordingPool()
    with patch.object(session_admission, "get_session_pool", return_value=pool), patch.object(
        lifecycle, "get_session_pool", return_value=pool,
    ):
        lease = await session_admission.acquire(SID)
        try:
            assert await lifecycle.interrupt_session(SID)
            assert lease.stop_requested is True
            assert session_admission.stop_requested(SID)
        finally:
            session_admission.close(lease)
        clean = await session_admission.acquire(SID)
        try:
            assert not session_admission.stop_requested(SID)
        finally:
            session_admission.close(clean)
