"""Every ``except RunnerUnreachable`` decides what "it may have applied" means.

``control.MaybeApplied`` (a timeout, a dropped answer or any 5xx) subclasses
``RunnerUnreachable``, so a plain ``except RunnerUnreachable`` also catches a
call the peer may have carried out. Treating that as "nothing happened" can
lose work or do it twice. Each such handler must handle ``MaybeApplied``
itself (an earlier handler of the same ``try`` that catches only
``MaybeApplied``, or ``MaybeApplied`` / ``may_have_applied`` in its body) or
say why it need not with a ``# maybe-applied: <why>`` comment on its
``except`` line or right below it.

This lives in the policy suite, which runs on every backend change: removing a
marker changes no code, so a test chosen by the code a PR touches would miss it.
"""
import ast
import io
import re
import tokenize
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKER = re.compile(r"#\s*maybe-applied:\s*\S")
CLASSES = {"RunnerUnreachable", "MaybeApplied"}
MAYBE_NAMES = {"MaybeApplied", "may_have_applied"}

# Not decided yet, with how many such handlers each function holds. Remove an
# entry once its handlers are explicit; the test fails when a count changes,
# so a new undecided handler in the same function is not let through.
UNDECIDED = {
    # Another workstream owns this file: a Git action that times out (up to
    # 300 s) is still reported there as "unreachable".
    ("app/api/git_owner.py", "routed"): 1,
    ("app/api/git_owner.py", "_route_project_git"): 1,
    # A removal whose answer is lost keeps the requester's old setup rows, so
    # a stale failure can come back; needs a requester-side fix.
    ("app/api/project_workers.py", "remove_from_worker"): 1,
}


def _aliases(tree):
    """Local names bound to the two exception classes (imports and assignments)."""
    names = {name: name for name in CLASSES}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in CLASSES:
                    names[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            resolved = _class_of(node.value, names)
            if resolved:
                names[node.targets[0].id] = resolved
    return names


def _class_of(node, names):
    if isinstance(node, ast.Attribute) and node.attr in CLASSES:
        return node.attr
    if isinstance(node, ast.Name):
        return names.get(node.id)
    return None


def _caught(handler, names):
    """The exception classes a handler lists (``control.X``, ``X`` or an alias)."""
    if handler.type is None:
        return set()
    items = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {name for name in (_class_of(item, names) for item in items) if name}


def _mentions_maybe(handler):
    for statement in handler.body:
        for node in ast.walk(statement):
            name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
            if isinstance(node, (ast.Attribute, ast.Name)) and name in MAYBE_NAMES:
                return True
    return False


def _comment_lines(source):
    return {token.start[0]: token.string for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT}


def undecided_handlers(source):
    """``(line, enclosing function)`` of each handler that does not decide."""
    tree = ast.parse(source)
    names = _aliases(tree)
    comments = _comment_lines(source)
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, (ast.Try, ast.TryStar)):
            maybe_first = False
            for handler in node.handlers:
                caught = _caught(handler, names)
                if "RunnerUnreachable" not in caught:
                    # Only a handler that takes MaybeApplied alone sends it
                    # elsewhere; one listing both treats them the same.
                    maybe_first = maybe_first or "MaybeApplied" in caught
                    continue
                if maybe_first or _mentions_maybe(handler):
                    continue
                # The except line(s) and comment lines before the first statement.
                last = max(handler.lineno, handler.body[0].lineno - 1)
                if not any(MARKER.search(comments.get(line, "")) for line in range(handler.lineno, last + 1)):
                    found.append((handler.lineno, function))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


def test_every_runner_unreachable_handler_decides_maybe_applied():
    violations, undecided = [], Counter()
    for path in sorted((ROOT / "app").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for line, function in undecided_handlers(path.read_text(encoding="utf-8")):
            if (relative, function) in UNDECIDED:
                undecided[(relative, function)] += 1
            else:
                violations.append(f"{relative}:{line} in {function}")
    assert violations == [], (
        "These handlers also catch control.MaybeApplied (the call may have been applied). Handle it "
        "first, or add '# maybe-applied: <why>' on the except line saying why it need not:\n"
        + "\n".join(violations))
    changed = {key: (count, undecided.get(key, 0)) for key, count in UNDECIDED.items()
               if undecided.get(key, 0) != count}
    assert not changed, (
        "UNDECIDED no longer matches (expected, found) per function: decide a new handler there, "
        f"or lower the count once one is decided: {changed}")


def test_the_check_tells_a_deciding_handler_from_one_that_does_not():
    source = '''
from app.network.control import RunnerUnreachable as Offline
Gone = control.RunnerUnreachable

async def plain():
    try:
        await call()
    except control.RunnerUnreachable:
        pass

async def maybe_first():
    try:
        await call()
    except control.MaybeApplied:
        raise
    except control.RunnerUnreachable:
        pass

async def both_in_one():
    try:
        await call()
    except (control.MaybeApplied, control.RunnerUnreachable):
        retry()

async def reads_the_type():
    try:
        await call()
    except (control.RunnerUnreachable, ValueError) as exc:
        if control.may_have_applied(exc):
            raise

async def imported_alias():
    try:
        await call()
    except Offline:
        retry()

async def assigned_alias():
    try:
        await call()
    except (ValueError,
            Gone):
        retry()

async def marked_inline():
    try:
        await call()
    except control.RunnerUnreachable:  # maybe-applied: a read, safe to repeat
        pass

async def marked_below():
    try:
        await call()
    except RunnerUnreachable:
        # maybe-applied: keyed by id, a repeat is dropped there
        pass

async def empty_marker():
    try:
        await call()
    except RunnerUnreachable:  # maybe-applied:
        pass

async def marker_too_late():
    try:
        await call()
    except RunnerUnreachable:
        pass  # maybe-applied: below the first statement does not count

async def group():
    try:
        await call()
    except* control.RunnerUnreachable:
        pass

async def outer():
    async def inner():
        try:
            await call()
        except control.RunnerUnreachable:
            pass
'''
    assert [function for _, function in undecided_handlers(source)] == [
        "plain", "both_in_one", "imported_alias", "assigned_alias", "empty_marker", "marker_too_late",
        "group", "inner"]
