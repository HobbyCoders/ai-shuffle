"""Every ``except RunnerUnreachable`` decides what "it may have applied" means.

``control.MaybeApplied`` (a timeout, a dropped answer or any 5xx) subclasses
``RunnerUnreachable``, so a plain ``except RunnerUnreachable`` also catches a
call the peer may have carried out. Treating that as "nothing happened" can
lose work or do it twice. Each such handler must handle ``MaybeApplied``
itself (an earlier handler of the same ``try``, or ``MaybeApplied`` /
``may_have_applied`` in its body) or say why it need not with a
``# maybe-applied: <why>`` comment on its ``except`` line or right below it.
"""
import ast
import io
import re
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MARKER = re.compile(r"#\s*maybe-applied:\s*\S")
MAYBE_NAMES = {"MaybeApplied", "may_have_applied"}

# Not decided yet: a Git action that times out (up to 300 s) is still
# reported as "unreachable" there. Remove an entry once its handler is
# explicit; the test fails while an entry no longer matches a handler.
UNDECIDED = {
    ("app/api/git_owner.py", "routed"),
    ("app/api/git_owner.py", "_route_project_git"),
}


def _caught(handler):
    """Exception names a handler lists (``control.X`` and bare ``X``)."""
    if handler.type is None:
        return set()
    items = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {item.attr if isinstance(item, ast.Attribute) else getattr(item, "id", "") for item in items}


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
    comments = _comment_lines(source)
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, (ast.Try, ast.TryStar)):
            maybe_first = False
            for handler in node.handlers:
                caught = _caught(handler)
                if "MaybeApplied" in caught:
                    maybe_first = True
                    continue
                if "RunnerUnreachable" not in caught or maybe_first or _mentions_maybe(handler):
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
    violations, undecided = [], set()
    for path in sorted((ROOT / "app").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        for line, function in undecided_handlers(path.read_text(encoding="utf-8")):
            if (relative, function) in UNDECIDED:
                undecided.add((relative, function))
            else:
                violations.append(f"{relative}:{line} in {function}")
    assert violations == [], (
        "These handlers also catch control.MaybeApplied (the call may have been applied). Handle it "
        "first, or add '# maybe-applied: <why>' on the except line saying why it need not:\n"
        + "\n".join(violations))
    assert undecided == UNDECIDED, f"Remove the stale UNDECIDED entries: {sorted(UNDECIDED - undecided)}"


def test_the_check_tells_a_deciding_handler_from_one_that_does_not():
    source = '''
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

async def reads_the_type():
    try:
        await call()
    except (control.RunnerUnreachable, ValueError) as exc:
        if control.may_have_applied(exc):
            raise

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
'''
    assert [function for _, function in undecided_handlers(source)] == ["plain", "empty_marker", "marker_too_late"]
