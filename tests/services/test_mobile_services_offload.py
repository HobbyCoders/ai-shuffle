"""The fal catalog must not write its file from the loop.

A synchronous write made directly from one of its coroutines stalls every
other request on the worker until it is done.

These tests assert by identity: the write must run on a thread that is not
the loop thread.
"""

import threading
from unittest.mock import patch


from app.services.fal_catalog import CatalogModel, FalCatalogService


class _ThreadSpy:
    """Stand in for a blocking function, recording the thread each call ran on."""

    def __init__(self, return_value=None):
        self._return_value = return_value
        self.threads: list[int] = []
        self.calls: list[tuple] = []

    def __call__(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        self.calls.append((args, kwargs))
        return self._return_value


# ═══ fal_catalog — the catalog file ═════════════════════════════════════════


class TestFalCatalogOffload:
    async def test_refresh_persists_off_the_loop(self, loop_thread, tmp_path):
        """``_write`` serialises about 1,500 models with their schemas. A
        refresh runs behind chats, so an inline write stalled every other
        request for as long as it took.
        """
        models = [
            CatalogModel(
                endpoint_id="fal-ai/x",
                display_name="X",
                category="text-to-image",
                description="",
            )
        ]
        service = FalCatalogService(path=tmp_path / "fal-catalog.json")
        persist = _ThreadSpy()

        async def _fetch(api_key=None):
            return models, True

        with patch.object(service, "_fetch_all_models", _fetch), \
             patch.object(service, "_write", persist):
            count = await service.refresh()

        assert count == 1
        assert persist.threads and loop_thread not in persist.threads
