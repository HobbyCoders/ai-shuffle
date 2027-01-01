"""Owner-selected terminal targets. No agent tool calls this module."""
from __future__ import annotations

import asyncio
import base64
import logging
from collections import deque

import httpx

from app.core import terminals as service
from app.core.terminals import TerminalError
from app.db.async_database import run_sync
from app.network import control, runners, terminal_relay, transport

logger = logging.getLogger(__name__)
PROBE_TIMEOUT_SECONDS = 3
PROBE_CONNECT_SECONDS = 1
# Typed input that may wait for the peer to answer the write before it.
INPUT_MAX_PENDING_BYTES = 256 * 1024
# Keep the connection through a pause in typing: opening one costs several
# times the round trip of a key. Below the idle limit of common proxies (75 s).
RELAY_KEEPALIVE_SECONDS = 60


async def _peer_probe(worker_id):
    capped = transport.connect_timeout.set(PROBE_CONNECT_SECONDS)
    try:
        return await asyncio.wait_for(control.call(worker_id, "terminal", {"op": "probe"},
                                                  timeout=PROBE_TIMEOUT_SECONDS, secure=True), PROBE_TIMEOUT_SECONDS)
    finally:
        transport.connect_timeout.reset(capped)


READY = {"available": True, "reason_code": None, "reason": None}


def peer_reason(row):
    if not row["online"]:
        code, reason = "peer_offline", "That worker is offline."
    elif not terminal_relay.peer_targets_enabled():
        code, reason = "peer_terminals_disabled", "Turn on Terminals on other workers in Settings."
    elif row.get("capabilities", {}).get("terminal", 0) < service.PEER_TERMINAL_VERSION:
        code, reason = "peer_unsupported_or_disabled", "That worker needs an update, or has terminals on other workers turned off."
    elif not any(url.lower().startswith("https://") for url in row.get("endpoints", [])):
        code, reason = "https_required", "That worker needs an authenticated HTTPS route."
    else:
        return dict(READY)
    return {"available": False, "reason_code": code, "reason": reason}


async def peer_availability(row):
    state = peer_reason(row)
    if not state["available"]:
        return state
    try:
        probe = await _peer_probe(row["id"])
    except control.InsecureRoute:
        code, reason = "https_required", "That worker needs an authenticated HTTPS route."
    except Exception:
        code, reason = "peer_unavailable", "That worker did not answer the terminal availability check."
    else:
        if isinstance(probe, dict) and probe.get("available") is True:
            return state
        code = probe.get("reason_code") if isinstance(probe, dict) else None
        reasons = {"peer_terminals_disabled": "Turn on Terminals on other workers in Settings.",
                   "not_supported": "No usable PTY or shell on that worker."}
        if code not in reasons:
            code = "peer_unsupported_or_disabled"
        reason = reasons.get(code, "That worker needs an update before it can open terminals here.")
    return {"available": False, "reason_code": code, "reason": reason}


async def _worker_target(row):
    return {"kind": "worker", "worker_id": row["id"], "name": row["device_name"], **await peer_availability(row)}


async def targets(session_id, *, include_peers=True):
    result = []
    if include_peers and terminal_relay.peer_targets_enabled():
        rows = await run_sync(runners.directory)
        workers = [row for row in rows["runners"] if not row["is_self"]]
        result.extend(await asyncio.gather(*(_worker_target(row) for row in workers)))
    if session_id:
        from app.core.vault_access import broker, AccessDenied
        for grant in list(broker.grants.values()):
            if grant.session_id != session_id or grant.kind != "machine":
                continue
            try:
                grant = await broker.get(session_id, grant.id)
            except AccessDenied:
                continue
            if grant.writable:
                result.append({"kind": "ssh", "grant_id": grant.id, "name": grant.label or "Approved SSH machine",
                               "available": True})
    return result


class StreamTerminal(service.Terminal):
    """Remote streams share bounded scrollback, viewers and the socket protocol."""

    def __init__(self, *, session_id, who, cols, rows):
        super().__init__(shell={"name": "remote", "path": ""}, cwd="", folder_source="target",
                         session_id=session_id, created_by=who, worker_id="",
                         cols=service._clamp(cols, service.COLS_RANGE, service.DEFAULT_COLS),
                         rows=service._clamp(rows, service.ROWS_RANGE, service.DEFAULT_ROWS))
        self.task = None

    def refresh_busy(self):
        return False

    def holds_bracketed_paste(self):
        # A remote program can print mode sequences: they are not proof that
        # the remote line discipline will hold a multi-line paste unexecuted.
        return False

    def kill_now(self):
        if self.task:
            self.task.cancel()

    async def kill(self):
        self._closing = True
        self.kill_now()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)


class PeerTerminal(StreamTerminal):
    """A shell on another worker.

    Every relay call crosses the network, so nothing the owner does waits for
    one: keys typed during a round trip go together in the next write, a resize
    does not wait for the output poll, and one client keeps its connections.
    """

    async def start(self, target, request, options):
        self.target = {"kind": "worker", "worker_id": target.worker_id}
        try:
            self.lease = terminal_relay.authorize(request, self.created_by, target.worker_id)
        except PermissionError as exc:
            raise TerminalError("too_many_terminals", str(exc), 429) from None
        self.pending_size = None
        self._input = deque()  # In order: typed bytes, or a paste as (text, future of its mode).
        self._sender = None
        self._peer_closed = False
        self._client = httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(
            keepalive_expiry=RELAY_KEEPALIVE_SECONDS))
        try:
            info = (await self.call("open", options=options, proof=target.proof.model_dump() if target.proof else None))["terminal"]
        except BaseException as exc:
            terminal_relay.forget(self.lease)
            await self._client.aclose()
            logger.info("peer terminal open refused worker=%s code=%s by=%s", target.worker_id,
                        getattr(exc, "code", type(exc).__name__), self.created_by)
            raise
        self.shell, self.cwd = info["shell"], info["cwd"]
        self.state = info["state"]
        # The recipient logs its side; this is the source worker's record.
        logger.info("peer terminal opened worker=%s terminal=%s shell=%s by=%s",
                    target.worker_id, self.id, self.shell, self.created_by)
        self.task = asyncio.create_task(self.pump())
        self.task.add_done_callback(lambda _: terminal_relay.forget(self.lease))

    async def paste(self, text):
        self._require_open()
        mode = asyncio.get_running_loop().create_future()
        self._input.append((text, mode))
        self._send_soon()
        return await mode

    async def call(self, op, **body):
        try:
            result = await control.call(self.target["worker_id"], "terminal",
                                        {"lease": self.lease, "op": op, **body}, timeout=15, secure=True,
                                        client=self._client)
        except Exception as exc:
            raise TerminalError("peer_unavailable", "The terminal worker is unavailable or owner access expired.", 503) from exc
        if "error" in result:
            error = result["error"]
            # Previous recipients omit the flag on retryable folder checks.
            # Preserve that contract; newer peers explicitly distinguish races.
            raise TerminalError(error["code"], error["message"], error["status"],
                                retryable=error.get("retryable", error["code"] == "bad_folder") is True)
        return result

    async def pump(self):
        try:
            while True:
                reply = await self.call("read")
                data = base64.b64decode(reply["data"], validate=True)
                if data:
                    self._on_output(data)
                state = reply["terminal"]
                if state["busy"] != self.busy:
                    self.busy = state["busy"]
                    self.broadcast_state()
                if state["state"] == service.STATE_EXITED:
                    self._on_exit(state["exit_code"] or 0)
                    return
        except (Exception, asyncio.CancelledError):
            self._on_exit(-1)
        finally:
            await self._close_peer()

    async def _close_peer(self):
        if self._peer_closed:
            return
        self._peer_closed = True
        if self._sender:
            self._sender.cancel()
        self._drop_input(TerminalError("terminal_exited", "This terminal has exited.", 409))
        logger.info("peer terminal closed worker=%s terminal=%s", self.target["worker_id"], self.id)
        try:
            # Revocation only reduces access, so it remains valid if the owner
            # credential expired or the reader was cancelled before starting.
            await self.call("revoke")
        except TerminalError:
            pass  # The recipient's lease deadline kills an unreachable PTY.
        finally:
            terminal_relay.forget(self.lease)
            await self._client.aclose()

    async def kill(self):
        try:
            await super().kill()
        finally:
            await self._close_peer()

    def _takes_input(self):
        return not (self._closing or self._peer_closed or self.state == service.STATE_EXITED)

    def _require_open(self):
        if not self._takes_input():
            raise TerminalError("terminal_exited", "This terminal has exited.", 409)

    async def write(self, data):
        self._require_open()
        if sum(len(item) for item in self._input if isinstance(item, bytearray)) + len(data) > INPUT_MAX_PENDING_BYTES:
            raise TerminalError("terminal_unresponsive", "The terminal isn't reading input right now. Try again in a moment.", 409)
        if not self._input or not isinstance(self._input[-1], bytearray):
            self._input.append(bytearray())
        self._input[-1] += data
        self._send_soon()

    def _send_soon(self):
        if self._takes_input() and (self._sender is None or self._sender.done()):
            self._sender = asyncio.create_task(self._send())

    async def _send(self):
        """Send the waiting size and input, one call at a time so order holds.

        Each turn makes one call, so nothing is sent once the shell starts to
        close, whichever way it closes.
        """
        while self._takes_input() and (self.pending_size or self._input):
            paste = False
            try:
                if self.pending_size:
                    (cols, rows), self.pending_size = self.pending_size, None
                    await self.call("resize", cols=cols, rows=rows)
                elif isinstance(self._input[0], bytearray):
                    data = base64.b64encode(self._input.popleft()).decode("ascii")
                    await self.call("write", data=data)
                else:
                    paste = True
                    await self._send_paste(*self._input.popleft())
            except TerminalError as exc:
                # The rest of a command whose start may be lost must not run.
                # A paste tells its own caller; anything else lost goes to the viewers.
                if self._drop_input(exc) or not paste:
                    for viewer in list(self.viewers):
                        viewer.push_state({"type": "error", "code": exc.code, "message": exc.message})

    async def _send_paste(self, text, mode):
        try:
            result = (await self.call("paste", text=text))["mode"]
        except BaseException as exc:
            if not mode.done():
                mode.set_exception(exc if isinstance(exc, TerminalError) else
                                   TerminalError("terminal_exited", "This terminal has exited.", 409))
            raise
        if not mode.done():  # Its caller may have gone away.
            mode.set_result(result)

    def _drop_input(self, error):
        """Discard everything waiting and tell its pastes. True if typed input was lost."""
        dropped = list(self._input)
        self._input.clear()
        for item in dropped:
            if not isinstance(item, bytearray) and not item[1].done():
                item[1].set_exception(error)
        return any(isinstance(item, bytearray) for item in dropped)

    def resize(self, cols, rows):
        self.cols = service._clamp(cols, service.COLS_RANGE, self.cols)
        self.rows = service._clamp(rows, service.ROWS_RANGE, self.rows)
        self.pending_size = (self.cols, self.rows)
        self._send_soon()


class SSHTerminal(StreamTerminal):
    async def start(self, target):
        import asyncssh
        from app.core.vault_access import broker, AccessDenied
        self.broker = broker
        try:
            grant = await broker.get(self.session_id, target.grant_id)
            if grant.kind != "machine" or not grant.writable:
                raise AccessDenied("Choose a writable machine grant.")
            self.grant = grant
            self.target = {"kind": "ssh", "grant_id": grant.id}
            # Include connection setup in revocation cancellation, not only the reader.
            opening = asyncio.current_task()
            grant.tasks.add(opening)
            try:
                self.connection = await broker.connection(grant)
                try:
                    self.process = await self.connection.create_process(
                        term_type="xterm-256color", term_size=(self.cols, self.rows), encoding=None, stderr=asyncssh.STDOUT)
                except BaseException:
                    self.connection.close()
                    raise
            finally:
                grant.tasks.discard(opening)
        except AccessDenied as exc:
            raise TerminalError("grant_unavailable", "Choose an active writable SSH machine grant for this chat.", 403) from exc
        except Exception as exc:
            raise TerminalError("ssh_failed", "The approved SSH connection could not be opened.", 502) from exc
        self.shell = "ssh"
        self.state = service.STATE_LIVE
        self.task = asyncio.create_task(self.pump())
        grant.tasks.add(self.task)
        # Revocation may cancel the task before its coroutine first runs.
        self.task.add_done_callback(self._finished)

    def _finished(self, task):
        self.connection.close()
        self.grant.tasks.discard(task)
        if self.state != service.STATE_EXITED:
            self._on_exit(-1)

    async def pump(self):
        try:
            while True:
                await self.broker.get(self.session_id, self.grant.id)
                try:
                    data = await asyncio.wait_for(self.process.stdout.read(service.OUTPUT_FRAME_BYTES), 1)
                except asyncio.TimeoutError:
                    continue
                if not data:
                    break
                self._on_output(data)
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            self.connection.close()
            self.grant.tasks.discard(asyncio.current_task())
            self._on_exit(self.process.exit_status if self.process.exit_status is not None else -1)

    async def write(self, data):
        from app.core.vault_access import AccessDenied
        try:
            await self.broker.get(self.session_id, self.grant.id)
            if self.state == service.STATE_EXITED:
                raise AccessDenied("Terminal exited")
            self.process.stdin.write(data)
            await asyncio.wait_for(self.process.stdin.drain(), service.WRITE_TIMEOUT_SECONDS)
        except Exception as exc:
            raise TerminalError("grant_unavailable", "SSH access expired or the terminal closed.", 403) from exc

    def resize(self, cols, rows):
        self.cols = service._clamp(cols, service.COLS_RANGE, self.cols)
        self.rows = service._clamp(rows, service.ROWS_RANGE, self.rows)
        if self.state != service.STATE_EXITED:
            self.process.change_terminal_size(self.cols, self.rows)


async def create(registry, body, who, request):
    target = body.target
    if registry.count >= registry.limit:
        raise TerminalError("limit_reached", "Close a terminal before opening another.", 409)
    if target.kind == "worker":
        match = False
        if terminal_relay.peer_targets_enabled():
            directory = await run_sync(runners.directory)
            row = next((row for row in directory["runners"]
                        if row["id"] == target.worker_id and not row["is_self"]), None)
            if row:
                match = (await peer_availability(row))["available"]
    else:
        choices = await targets(body.session_id, include_peers=False)
        match = any(row["kind"] == target.kind and row.get("grant_id") == target.grant_id for row in choices)
    if not match:
        raise TerminalError("target_unavailable", "Choose an online terminal worker or an approved SSH grant.", 400)
    cls = PeerTerminal if target.kind == "worker" else SSHTerminal
    terminal = cls(session_id=body.session_id, who=who, cols=body.cols, rows=body.rows)
    # Reserve capacity across network awaits, then remove a failed open.
    if registry.count >= registry.limit:
        raise TerminalError("limit_reached", "Close a terminal before opening another.", 409)
    registry._terminals[terminal.id] = terminal
    try:
        if isinstance(terminal, PeerTerminal):
            # The folder, chat and shell come from the signed proof on the receiver.
            await terminal.start(target, request, {"cols": terminal.cols, "rows": terminal.rows})
        else:
            if body.cwd or body.shell:
                raise TerminalError("bad_target_options", "SSH opens the approved account's login shell and home folder.", 400)
            await terminal.start(target)
    except BaseException:
        registry._terminals.pop(terminal.id, None)
        raise
    return terminal
