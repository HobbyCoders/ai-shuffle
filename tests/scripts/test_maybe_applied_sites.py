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
import hashlib
import io
import re
import tokenize
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKER = re.compile(r"#\s*maybe-applied:\s*\S")
CLASSES = {"RunnerUnreachable", "MaybeApplied"}
TRACKED = CLASSES | {"may_have_applied"}
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

# Not decided yet: (file, function, fingerprint of the guarded statements and
# the handler). A fingerprint names one handler, so a new or rewritten handler
# never inherits an entry; the test fails when an entry no longer matches.
UNDECIDED = {
    # Another workstream owns this file: a Git action that times out (up to
    # 300 s) is still reported there as "unreachable".
    ("app/api/git_owner.py", "routed", "60d35db86d"),  # control.call(owner, "session-git", ...)
    ("app/api/git_owner.py", "_route_project_git", "afb4ee3dfc"),  # control.call(target, "project-git", ...)
    # A removal whose answer is lost keeps the requester's old setup rows, so
    # a stale failure can come back; needs a requester-side fix.
    ("app/api/project_workers.py", "remove_from_worker", "4f7950f6d9"),  # control.call(target_id, setup.ACTION, remove)
}


def _resolve(node, names):
    """The tracked name *node* stands for in a scope whose bindings are *names*."""
    if isinstance(node, ast.Attribute) and node.attr in TRACKED:
        return node.attr
    if isinstance(node, ast.Name):
        return names.get(node.id)
    return None


def _scope(body, outer, shadowed=()):
    """Bindings seen inside one scope: *outer* plus what its own statements
    bind (imports and assignments, not those of nested functions or classes).
    A name bound to anything else hides the outer meaning."""
    names = dict(outer)
    names.update({name: None for name in shadowed})

    def bind(node):
        if isinstance(node, SCOPES):
            names[node.name] = None
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names[alias.asname or alias.name] = alias.name if alias.name in TRACKED else None
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names[alias.asname or alias.name.split(".")[0]] = None
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = _resolve(node.value, names) if node.value is not None else None
            for target in targets:
                if isinstance(target, ast.Name):
                    names[target.id] = value
        for child in ast.iter_child_nodes(node):
            bind(child)

    for statement in body:
        bind(statement)
    return names


def _caught(handler, names):
    """The exception classes a handler lists (``control.X``, ``X`` or an alias)."""
    if handler.type is None:
        return set()
    items = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {name for name in (_resolve(item, names) for item in items) if name in CLASSES}


def _mentions_maybe(handler, names):
    return any(_resolve(node, names) in {"MaybeApplied", "may_have_applied"}
               for statement in handler.body for node in ast.walk(statement))


def _comment_lines(source):
    return {token.start[0]: token.string for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT}


def _fingerprint(source, try_node, handler):
    """Short digest of the guarded statements and the handler's own text."""
    parts = [ast.get_source_segment(source, node) or "" for node in [*try_node.body, handler]]
    return hashlib.sha256(" ".join(" ".join(parts).split()).encode()).hexdigest()[:10]


def undecided_handlers(source):
    """``(line, enclosing function, fingerprint)`` of each handler that does not decide."""
    tree = ast.parse(source)
    comments = _comment_lines(source)
    found = []

    def check(node, function, names):
        maybe_first = False
        for handler in node.handlers:
            caught = _caught(handler, names)
            if "RunnerUnreachable" not in caught:
                # Only a handler that takes MaybeApplied alone sends it
                # elsewhere; one listing both treats them the same.
                maybe_first = maybe_first or "MaybeApplied" in caught
                continue
            if maybe_first or _mentions_maybe(handler, names):
                continue
            # The except line(s) and comment lines before the first statement.
            last = max(handler.lineno, handler.body[0].lineno - 1)
            if not any(MARKER.search(comments.get(line, "")) for line in range(handler.lineno, last + 1)):
                found.append((handler.lineno, function, _fingerprint(source, node, handler)))

    def visit(node, function, names):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = [arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)]
            function, names = node.name, _scope(node.body, names, params)
        elif isinstance(node, ast.ClassDef):
            # A class body is a scope of its own that its methods do not see.
            inner = _scope(node.body, names)
            for child in node.body:
                visit(child, function, names if isinstance(child, SCOPES) else inner)
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            check(node, function, names)
        for child in ast.iter_child_nodes(node):
            visit(child, function, names)

    visit(tree, None, _scope(tree.body, {name: name for name in TRACKED}))
    return found


def test_every_runner_unreachable_handler_decides_maybe_applied():
    violations, undecided = [], Counter()
    for path in sorted((ROOT / "app").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for line, function, fingerprint in undecided_handlers(path.read_text(encoding="utf-8")):
            if (relative, function, fingerprint) in UNDECIDED:
                undecided[(relative, function, fingerprint)] += 1
            else:
                violations.append(f"{relative}:{line} in {function} [{fingerprint}]")
    assert violations == [], (
        "These handlers also catch control.MaybeApplied (the call may have been applied). Handle it "
        "first, or add '# maybe-applied: <why>' on the except line saying why it need not:\n"
        + "\n".join(violations))
    stale = sorted(key for key in UNDECIDED if undecided[key] != 1)
    assert not stale, f"These UNDECIDED entries no longer name exactly one handler; remove or update them: {stale}"


SAMPLE = '''
from app.network.control import RunnerUnreachable as Offline
Gone = control.RunnerUnreachable
Retryable = TimeoutError
Uncertain = control.MaybeApplied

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

async def reads_an_alias():
    try:
        await call()
    except control.RunnerUnreachable as exc:
        if isinstance(exc, Uncertain):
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

async def module_meaning():
    try:
        await call()
    except Retryable:
        raise
    except control.RunnerUnreachable:
        retry()

async def local_meaning():
    Retryable = control.MaybeApplied
    try:
        await call()
    except Retryable:
        raise
    except control.RunnerUnreachable:
        pass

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

async def two_paths():
    try:
        await call("one")
    except control.RunnerUnreachable:
        pass
    try:
        await call("two")
    except control.RunnerUnreachable:
        pass
'''


def test_the_check_tells_a_deciding_handler_from_one_that_does_not():
    found = undecided_handlers(SAMPLE)
    assert [function for _, function, _ in found] == [
        "plain", "both_in_one", "imported_alias", "assigned_alias", "module_meaning", "empty_marker",
        "marker_too_late", "group", "inner", "two_paths", "two_paths"]
    # Two paths in one function get their own keys, so one cannot take over another's entry.
    keys = {(function, fingerprint) for _, function, fingerprint in found}
    assert len(keys) == len(found)
