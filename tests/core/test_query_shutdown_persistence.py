"""A disconnect must not cancel a retired query between saving and its terminal."""
import sys

import pytest



@pytest.mark.skipif(sys.platform == "win32", reason="POSIX production stop_group")
def test_real_http_query_finishes_delayed_write_after_owner_disconnect(tmp_path):
    from tests.core.test_query_shutdown_budget import run_query_shutdown_probe

    run_query_shutdown_probe(tmp_path, "stalled", 10, "/api/v1/query", persist_delay=2)
