"""Monitor builtin: fluid owns the shape, the host injects the spawner."""

import asyncio

import pytest

from fluid.tools.builtins import register_builtins
from fluid.tools.builtins.monitor import BUDGET_EXTRA_KEY, handler, spawn_warning, unbounded_reason
from fluid.tools.registry import (
    BackgroundTaskReceipt,
    ToolCtx,
    ToolOutcome,
    ToolRegistry,
)


@pytest.mark.asyncio
async def test_receipt_result_notifies_session_lifecycle():
    seen = []

    async def spawn(input, ctx):
        return BackgroundTaskReceipt(
            task_id="mon-1", worker_session_id=None, description="ci check"
        )

    async def started(receipt):
        seen.append(receipt)

    ctx = ToolCtx(extra={"monitor_spawn": spawn, "background_task_started": started})
    out = await handler({"command": "npm run build"}, ctx)
    assert not out.is_error
    assert out.background_task == seen[0]
    assert out.background_task.task_id == "mon-1"


@pytest.mark.parametrize("command", [
    "while true; do sleep 30; done",
    "while :; do gh pr checks 12; sleep 30; done",
    "until gh pr checks 12; do sleep 30; done",
    "for((;;)); do echo x; done",
    "tail -f server.log",
    "inotifywait -m ./src",
    "watch -n 5 kubectl get pods",
    "docker compose logs -f web",
])
def test_lint_flags_unbounded_commands(command):
    assert unbounded_reason(command) is not None
    warning = spawn_warning(command)
    assert warning is not None and "no time budget" in warning


def test_lint_flags_the_match_all_glob():
    # The audited CI watcher: `*""*` survives quote removal as `**`, so the
    # "still pending" arm matched every status and the break arm was dead.
    command = (
        'while true; do s=$(gh pr view 12 --json state -q .state); '
        'case $s in *pending*|*""*) sleep 30;; *) break;; esac; done'
    )
    warning = spawn_warning(command)
    assert warning is not None
    assert "matches EVERY string" in warning
    assert "no time budget" in warning


@pytest.mark.parametrize("command", [
    "npm run dev",
    "vite",
    "npx vite --host 0.0.0.0",
    "vite preview",
    "pnpm dev -- --port 8010",
    "uvicorn app.main:app --port 8010",
    "python manage.py runserver 0.0.0.0:8000",
    "cloudflared tunnel run demo",
])
def test_lint_points_a_server_at_serves(command):
    warning = spawn_warning(command)
    assert warning is not None and "serves: true" in warning
    # …and says nothing once the model has actually declared it.
    assert spawn_warning(command, serves=True) is None


@pytest.mark.asyncio
async def test_warning_is_stapled_to_the_receipt():
    async def spawn(input, ctx):
        return BackgroundTaskReceipt(task_id="mon-unbounded")

    out = await handler(
        {"command": "while true; do sleep 30; done"},
        ToolCtx(extra={"monitor_spawn": spawn}),
    )
    # Warn, never refuse: the spawn still happened and the receipt still has
    # its task id — the warning rides along with it.
    assert not out.is_error
    assert out.background_task.task_id == "mon-unbounded"
    assert "mon-unbounded" in out.text
    assert "no time budget" in out.text


@pytest.mark.asyncio
async def test_serves_marks_the_receipt_and_changes_the_park_instruction():
    seen = []

    async def spawn(input, ctx):
        # A host that knows nothing about `serves` — fluid owns the shape, so
        # the flag must land on the receipt anyway.
        return BackgroundTaskReceipt(task_id="mon-serve")

    async def started(receipt):
        seen.append(receipt)

    out = await handler(
        {"command": "npm run dev", "serves": True},
        ToolCtx(extra={"monitor_spawn": spawn, "background_task_started": started}),
    )
    assert out.background_task.serves is True
    assert seen[0].serves is True
    assert "NOT parked on it" in out.text
    assert "Do not sleep or poll waiting on it" in out.text


@pytest.mark.asyncio
async def test_serves_from_a_mapping_result():
    async def spawn(input, ctx):
        return {"task_id": "mon-serve-2"}

    out = await handler(
        {"command": "uvicorn app:app", "serves": True},
        ToolCtx(extra={"monitor_spawn": spawn}),
    )
    assert out.background_task.serves is True
    assert "mon-serve-2" in out.text


@pytest.mark.asyncio
async def test_mapping_and_outcome_results_normalized():
    async def spawn_mapping(input, ctx):
        return {"task_id": "mon-2", "text": "watching logs"}

    out = await handler(
        {"command": "tail -f app.log"},
        ToolCtx(extra={"monitor_spawn": spawn_mapping}),
    )
    assert not out.is_error
    assert out.background_task is not None
    assert out.background_task.task_id == "mon-2"
    # The host's own receipt text is preserved verbatim as the head; the
    # spawn-time lint (this command is a `tail -f`) only appends to it.
    assert out.text.startswith("watching logs")

    receipt = BackgroundTaskReceipt(task_id="mon-3")

    async def spawn_receipt(input, ctx):
        return ToolOutcome(text=f"ok {receipt.task_id}", background_task=receipt)

    out2 = await handler(
        {"command": "cargo build"}, ToolCtx(extra={"monitor_spawn": spawn_receipt})
    )
    assert out2.text == "ok mon-3" and out2.background_task is receipt


@pytest.mark.asyncio
async def test_spawn_error_is_surfaced_without_receipt():
    async def spawn(input, ctx):
        raise RuntimeError("spawn failed: no such file")

    # Registry.dispatch converts handler exceptions into error outcomes, so
    # exercise the same path the engine uses.
    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch("Monitor", {"command": "x"}, ToolCtx(extra={"monitor_spawn": spawn}))
    assert out.is_error
    assert out.background_task is None
    assert "spawn failed" in out.text


@pytest.mark.asyncio
async def test_spawn_crosses_parent_cancellation_boundary():
    spawned = asyncio.Event()
    release = asyncio.Event()
    registered = asyncio.Event()
    cancelled = asyncio.Event()

    async def spawn(input, ctx):
        spawned.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return BackgroundTaskReceipt(task_id="mon-detached")

    async def started(receipt):
        registered.set()

    tracked = set()
    call = asyncio.create_task(handler(
        {"command": "long-ci-run"},
        ToolCtx(extra={
            "monitor_spawn": spawn,
            "background_task_started": started,
            "background_spawn_tasks": tracked,
        }),
    ))
    await spawned.wait()
    call.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.wait_for(registered.wait(), timeout=1)
    await asyncio.sleep(0)
    assert not cancelled.is_set()
    assert not tracked


# ─── the host's budget: one number, three places it has to agree ─────────────
#
# The host appends "It carries a Ns time budget: if it is still running
# then, it is stopped and you are woken with a timeout" to the receipt. Fluid's
# warning then said the command "will hold the park until the session ends and
# you will never be woken". Both sentences arrived in one receipt in six
# audited sessions; models believed the alarming half and burned TaskStop +
# relaunch cycles on a task that was working, one of them leaving a ghost task
# behind.


def test_warning_with_a_budget_promises_the_wake_the_host_promises():
    warning = spawn_warning("while true; do sleep 30; done", budget_seconds=1200)
    assert warning is not None
    assert "1200s budget" in warning
    assert "woken with a timeout" in warning
    # The half models acted on, gone.
    assert "never be woken" not in warning
    assert "until the session ends" not in warning
    # And it says outright not to do the thing they did.
    assert "Do not stop and relaunch it" in warning


def test_budget_reaches_the_warning_through_the_tool_context():
    async def spawn(input, ctx):
        return BackgroundTaskReceipt(task_id="mon-budget")

    out = asyncio.run(
        handler(
            {"command": "tail -f build.log"},
            ToolCtx(extra={"monitor_spawn": spawn, BUDGET_EXTRA_KEY: 900}),
        )
    )
    assert "900s budget" in out.text
    assert "never be woken" not in out.text


# ─── iteration caps the detector used to miss ────────────────────────────────


@pytest.mark.parametrize("command", [
    # Count-and-break, the mirror image of the `-lt` shape already handled.
    'i=0; while true; do [ $i -ge 60 ] && break; i=$((i+1)); sleep 10; done',
    'n=0; while true; do n=$((n+1)); if [ $n -gt 30 ]; then break; fi; sleep 5; done',
    # Arithmetic spelling of the same cap.
    'i=0; while true; do ((i++)); ((i>=60)) && break; sleep 10; done',
    # A bare bail-out inside the body is a bound too.
    'while true; do gh pr checks 12 && break; sleep 20; done',
    'until false; do make -q && exit 0; sleep 15; done',
])
def test_lint_recognises_a_capped_loop(command):
    assert unbounded_reason(command) is None
    assert spawn_warning(command) is None


def test_refinement_carries_the_budget_into_the_registered_description():
    from fluid.tools.builtins import refine_builtin_descriptions

    registry = ToolRegistry()
    register_builtins(registry)
    refine_builtin_descriptions(registry, monitor_budget_seconds=1200)
    spec = registry.get("Monitor")
    assert spec is not None and "1200 seconds" in spec.description
    # Other builtins are untouched by it.
    assert "1200 seconds" not in registry.get("Bash").description

    plain = ToolRegistry()
    register_builtins(plain)
    refine_builtin_descriptions(plain)
    assert "1200" not in plain.get("Monitor").description


@pytest.mark.asyncio
async def test_background_receipt_hands_code_mode_its_task_id():
    # #2004: a code-mode cell reads r.task_id instead of scraping the receipt.
    async def spawn(input, ctx):
        return BackgroundTaskReceipt(task_id="mon-fields")

    out = await handler({"command": "make ci"}, ToolCtx(extra={"monitor_spawn": spawn}))
    assert out.result_fields == {"task_id": "mon-fields"}
