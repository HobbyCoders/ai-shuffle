"""Selected replay uses a store query when available and keeps legacy ordering."""



async def test_wake_bookkeeping_tracks_only_active_window_and_restores_first_source():
    from types import SimpleNamespace
    from fluid.engine.native import NativeLoop
    from fluid.events import TurnStarted
    from fluid.store.base import MemoryStore

    store = MemoryStore()
    await store.create_session("s")
    loop = object.__new__(NativeLoop)
    loop.store = store
    loop._compactor = SimpleNamespace(wake_turn_starts=set())
    for index in range(100):
        node_id = str(index)
        first, later = ("unpark", "user") if index % 2 == 0 else ("user", "unpark")
        await store.append_event("s", TurnStarted(session_id="s", seq=index * 2 + 1,
            node_id=node_id, source=first, model="synthetic", provider="synthetic"))
        # A later resume must never change the node's original source.
        await store.append_event("s", TurnStarted(session_id="s", seq=index * 2 + 2,
            node_id=node_id, source=later, model="synthetic", provider="synthetic"))
        nodes = [SimpleNamespace(node_id=str(i)) for i in range(max(0, index - 3), index + 1)]
        await loop._note_wake_turn_starts("s", nodes)
        active = {n.node_id for n in nodes}
        assert loop._wake_scan_nodes == active
        assert loop._wake_scan_examined == active
        wakes = {node_id for node_id in active if int(node_id) % 2 == 0}
        assert loop._compactor.wake_turn_starts == wakes
        assert loop._unpark_turn_starts == wakes
        assert len(loop._wake_scan_nodes) <= 4
    # Re-enter an evicted branch: the first event still wins, not its resume.
    await loop._note_wake_turn_starts("s", [SimpleNamespace(node_id="0")])
    assert loop._wake_scan_nodes == {"0"}
    assert loop._compactor.wake_turn_starts == {"0"}
    assert loop._unpark_turn_starts == {"0"}
    await loop._note_wake_turn_starts("s", [SimpleNamespace(node_id="1")])
    assert loop._wake_scan_nodes == {"1"}
    assert loop._compactor.wake_turn_starts == set()
    assert loop._unpark_turn_starts == set()


async def test_native_turn_producer_keeps_wake_replay_incremental():
    from fluid.engine.native import NativeLoop
    from fluid.events import TurnStarted, UserTurn
    from fluid.store.base import MemoryStore
    from tests.unit.test_store_tree import ScriptedProvider

    class CountingStore(MemoryStore):
        cursors = None
        decoded = 0

        async def iter_events_of_class(self, sid, seq, classes):
            if classes == (TurnStarted,):
                self.cursors.append(seq)
            for event in await self.events_since(sid, seq):
                if isinstance(event, classes):
                    if classes == (TurnStarted,):
                        self.decoded += 1
                    yield event

    store = CountingStore()
    store.cursors = []
    loop = NativeLoop(provider=ScriptedProvider(), store=store, model="synthetic")
    try:
        await loop.submit(UserTurn(content="first"))
        await loop.wait_turn()
        first_cursor = loop._wake_scan_seq
        assert first_cursor > 0
        await loop.submit(UserTurn(content="next"))
        await loop.wait_turn()
        assert store.cursors == [0, first_cursor]
        assert store.decoded == 2
        path = await store.load_path(loop.session_id)
        assert [n.message.role for n in path] == ["user", "assistant", "user", "assistant"]
        assert loop._wake_scan_examined == {n.node_id for n in path}
    finally:
        await loop.aclose()
