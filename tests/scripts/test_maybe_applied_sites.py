"""Every ``except RunnerUnreachable`` decides what "it may have applied" means.

``control.MaybeApplied`` (a timeout, a dropped answer or any 5xx) subclasses
``RunnerUnreachable``, so a plain ``except RunnerUnreachable`` also catches a
call the peer may have carried out. Treating that as "nothing happened" can
lose work or do it twice. Each such handler must handle ``MaybeApplied``
itself (an earlier handler of the same ``try`` that catches only
``MaybeApplied``, or a branch in its body on ``MaybeApplied`` /
``may_have_applied``) or
say why it need not with a ``# maybe-applied: <why>`` comment on its
``except`` line or right below it.

This lives in the policy suite, which runs on every backend change: removing a
marker changes no code, so a test chosen by the code a PR touches would miss it.
"""
import ast
import io
import re
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKER = re.compile(r"#\s*maybe-applied:\s*\S")
CLASSES = {"RunnerUnreachable", "MaybeApplied"}
TRACKED = CLASSES | {"may_have_applied"}
MAYBE = frozenset({"MaybeApplied", "may_have_applied"})
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
OTHER = frozenset({None})


def _resolve(node, names):
    """Every tracked name *node* may stand for (``None``: something else) in a
    scope whose bindings are *names*."""
    if isinstance(node, ast.Attribute) and node.attr in TRACKED:
        return frozenset({node.attr})
    if isinstance(node, ast.Name):
        return names.get(node.id, OTHER)
    return OTHER


def _scope(body, outer, shadowed=()):
    """Bindings seen inside one scope: *outer*, replaced for each name the
    scope's own statements bind (not those of nested functions or classes).
    A name bound more than once may mean any of its bindings, so a handler
    is judged by all of them, not by the last one."""
    local = {name: set(OTHER) for name in shadowed}

    def add(name, meanings):
        local.setdefault(name, set()).update(meanings)

    def bind(node):
        if isinstance(node, SCOPES):
            add(node.name, OTHER)
            return
        if isinstance(node, ast.Lambda):
            return
        valued = set()
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                add(alias.asname or alias.name, {alias.name} if alias.name in TRACKED else OTHER)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.asname or alias.name.split(".")[0], OTHER)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            meanings = _resolve(node.value, {**outer, **{k: frozenset(v) for k, v in local.items()}})
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    add(target.id, meanings)
                    valued.add(id(target))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            add(node.name, OTHER)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            add(node.id, OTHER)  # a loop, with, walrus or unpacking target
        for child in ast.iter_child_nodes(node):
            if id(child) not in valued:
                bind(child)

    for statement in body:
        bind(statement)
    return {**outer, **{name: frozenset(meanings) for name, meanings in local.items()}}


def _caught(handler, names):
    """What each exception class a handler lists may stand for."""
    if handler.type is None:
        return []
    items = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return [_resolve(item, names) for item in items]


def _branches_on_maybe(handler, names):
    """Whether the handler's body takes a branch on MaybeApplied (an ``if``,
    conditional expression, ``while`` or comprehension filter whose test reads
    it). A bare reference, such as one only logged, decides nothing."""
    tests = []
    for statement in handler.body:
        for node in ast.walk(statement):
            if isinstance(node, (ast.If, ast.IfExp, ast.While)):
                tests.append(node.test)
            elif isinstance(node, ast.comprehension):
                tests.extend(node.ifs)
    return any((meanings := _resolve(node, names)) <= MAYBE and meanings
               for test in tests for node in ast.walk(test))


def _comment_lines(source):
    return {token.start[0]: token.string for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT}


def undecided_handlers(source):
    """``(line, enclosing function)`` of each handler that does not decide."""
    tree = ast.parse(source)
    comments = _comment_lines(source)
    found = []

    def check(node, function, names):
        maybe_first = False
        for handler in node.handlers:
            caught = _caught(handler, names)
            if not any("RunnerUnreachable" in meanings for meanings in caught):
                # Only a handler that surely takes MaybeApplied alone sends it
                # elsewhere; one listing both treats them the same.
                maybe_first = maybe_first or any(meanings == {"MaybeApplied"} for meanings in caught)
                continue
            if maybe_first or _branches_on_maybe(handler, names):
                continue
            # The except line(s) and comment lines before the first statement.
            last = max(handler.lineno, handler.body[0].lineno - 1)
            if not any(MARKER.search(comments.get(line, "")) for line in range(handler.lineno, last + 1)):
                found.append((handler.lineno, function))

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

    visit(tree, None, _scope(tree.body, {name: frozenset({name}) for name in TRACKED}))
    return found


def test_every_runner_unreachable_handler_decides_maybe_applied():
    violations = [f"{path.relative_to(ROOT).as_posix()}:{line} in {function}"
                  for path in sorted((ROOT / "app").rglob("*.py"))
                  for line, function in undecided_handlers(path.read_text(encoding="utf-8"))]
    assert violations == [], (
        "These handlers also catch control.MaybeApplied (the call may have been applied). Handle it "
        "first, or add '# maybe-applied: <why>' on the except line saying why it need not:\n"
        + "\n".join(violations))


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

async def only_logs_it():
    try:
        await call()
    except control.RunnerUnreachable as exc:
        logger.warning("lost: %s", control.may_have_applied(exc))
        retry()

async def picks_by_it():
    try:
        await call()
    except control.RunnerUnreachable as exc:
        send(**({"maybe_applied": True} if isinstance(exc, control.MaybeApplied) else {}))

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

async def rebound():
    Retryable = TimeoutError
    try:
        await call()
    except Retryable:
        raise
    Retryable = control.MaybeApplied
    try:
        await call()
    except Retryable:
        raise
    except control.RunnerUnreachable:
        pass

async def unpacked():
    Retryable = control.MaybeApplied
    for Retryable in (TimeoutError,):
        pass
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
    assert [function for _, function in found] == [
        "plain", "both_in_one", "only_logs_it", "imported_alias", "assigned_alias", "module_meaning", "rebound",
        "unpacked", "empty_marker", "marker_too_late", "group", "inner", "two_paths", "two_paths"]
