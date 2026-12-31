"""Undo the packing of old chat events, of both logs that are packed
(``app.db.fluid_event_store`` and ``app.db.session_event_store``).

Only needed before deliberately going back to an app version that predates
packed events: such a version shows a packed chat without its old tool calls or
without its old messages. Run from the installed source with the worker's
interpreter:

    python -m app.maintenance.fluid_event_blocks --unpack

It checks the free disk space for both logs together, turns packing off on this
worker, and puts every packed event back as the row it was, with its sync
version, one block per transaction. The worker may keep running. Interrupted, it
can simply be run again. Packing stays off until

    python -m app.maintenance.fluid_event_blocks --allow-packing
"""
import argparse
from pathlib import Path

#: What a row costs beside its text: its header and columns, index entries, and
#: for a display event also its ``sync_records`` row; then the write-ahead log.
EVENT_ROW = 250
DISPLAY_ROW = 1500


def space_needed(totals, row_bytes=EVENT_ROW) -> int:
    """Bytes the rows of one log need: their text and as much write-ahead log,
    and what a row costs besides. The text is counted uncompressed, so this is
    more than the rows will take."""
    return 2 * totals["raw_bytes"] + row_bytes * totals["rows"]


def _progress(done: int, blocks: int) -> None:
    if done % 100 == 0:
        print(f"{done} of {blocks} blocks unpacked", flush=True)


def unpack_all(desktop_user_data=None) -> tuple[int, list[str]]:
    """``(events restored, chats with a block that could not be)``."""
    from app.db import base, event_blocks, fluid_event_store as store, session_event_store

    with base.get_db() as conn:
        cur = conn.cursor()
        fluid, display = store.packed_totals(cur), session_event_store.packed_totals(cur)
        if fluid["blocks"] or display["blocks"]:
            event_blocks.require_free_space(
                cur, space_needed(fluid) + space_needed(display, DISPLAY_ROW) + 1024 ** 3, desktop_user_data)
        # Waits for a packing step in progress; none can start after it.
        store.gate.turn_off(cur)
        session_event_store.gate.turn_off(cur)
    with base.get_db() as conn:
        keys = store.block_keys(conn.cursor())
    restored, failed = 0, []
    for done, (session_id, first_seq) in enumerate(keys, start=1):
        try:
            with base.get_db() as conn:
                restored += store.unpack(conn.cursor(), session_id, first_seq)
        except (store.DamagedBlockError, store.PackMismatch) as exc:
            print(exc)
            failed.append(session_id)
        _progress(done, len(keys))
    shown, unreadable = session_event_store.unpack_all(_progress)
    return restored + shown, sorted({*failed, *unreadable})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.maintenance.fluid_event_blocks", description=(
        "Undo the packing of old chat events before going back to an app version that cannot read them. "
        "Without an option no database is opened."
    ))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--unpack", action="store_true",
                        help="Put every packed event back as a row and turn packing off on this worker")
    action.add_argument("--allow-packing", action="store_true",
                        help="Undo the turning off: packing starts again after 24 healthy hours")
    parser.add_argument("--desktop-user-data", type=Path, help=(
        "Electron userData directory for a custom/preview desktop profile (not the worker DATA_DIR)"
    ))
    args = parser.parse_args(argv)
    if not (args.unpack or args.allow_packing):
        parser.print_help()
        return 0
    from app.core.config import UnnamedDataFolderError
    from app.db import base, fluid_event_store as store, session_event_store
    from app.maintenance.session_recall_cache import ManagedDataDirectoryError

    try:
        base.init_pool(min_conn=1, max_conn=1)
        if args.allow_packing:
            with base.get_db() as conn:
                store.gate.turn_on(conn.cursor())
                session_event_store.gate.turn_on(conn.cursor())
            print("Packing is allowed again; it starts after 24 healthy hours.")
            return 0
        restored, failed = unpack_all(args.desktop_user_data)
        print(f"Restored {restored} events; packing is off on this worker.")
        if failed:
            print(f"{len(failed)} chats still have a block that could not be restored: {', '.join(failed)}. "
                  "Do not go back to an older version: it would show them without those events.")
            return 1
        return 0
    except (UnnamedDataFolderError, ManagedDataDirectoryError) as exc:
        print(exc)
        return 1
    except Exception as exc:  # noqa: BLE001 — do not print connection or transcript details
        print(f"Stopped ({type(exc).__name__}). Every block is either fully restored or untouched; run it again.")
        return 1
    finally:
        base.close_pool()


if __name__ == "__main__":
    raise SystemExit(main())
