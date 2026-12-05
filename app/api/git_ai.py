"""
Git AI generation API endpoints.

Provides AI-powered generation for:
- Commit messages from diffs
- PR titles and descriptions from branch commits
- Branch names from user messages
"""

import re
import time
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends, Request, status

from app.core.git_service import git_service
from app.api.git_owner import session_git_action
from app.api.auth import require_auth
from app.api.common import check_project_access
from app.api.git_helpers import run_git, get_working_dir_async

from app.api.schemas.git import (
    GenerateCommitMessageRequest,
    GenerateCommitMessageResponse,
    GeneratePRDescriptionRequest,
    GeneratePRDescriptionResponse,
    GenerateBranchNameRequest,
    GenerateBranchNameResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# =============================================================================
# Branch Name Generation Helpers
# =============================================================================

# Common filler/stop words to strip from branch names
STOP_WORDS = {
    'a', 'an', 'the', 'is', 'it', 'in', 'on', 'at', 'to', 'for', 'of',
    'and', 'or', 'but', 'not', 'with', 'from', 'by', 'as', 'be', 'was',
    'are', 'been', 'has', 'have', 'had', 'do', 'does', 'did', 'will',
    'would', 'could', 'should', 'can', 'may', 'might', 'shall',
    'i', 'me', 'my', 'we', 'us', 'our', 'you', 'your', 'he', 'she',
    'they', 'them', 'their', 'this', 'that', 'these', 'those',
    'please', 'help', 'want', 'need', 'like', 'just', 'also',
    'hi', 'hello', 'hey', 'thanks', 'thank',
}

# Keyword hints for inferring prefix from the message when no explicit prefix is given
FIX_KEYWORDS = {'fix', 'bug', 'broken', 'crash', 'error', 'issue', 'wrong', 'fail', 'failing', 'regression', 'hotfix', 'patch'}
CHORE_KEYWORDS = {'chore', 'deps', 'dependency', 'upgrade', 'bump', 'ci', 'lint', 'format', 'cleanup', 'clean'}
DOCS_KEYWORDS = {'docs', 'documentation', 'readme', 'comment', 'comments', 'jsdoc', 'docstring'}
REFACTOR_KEYWORDS = {'refactor', 'restructure', 'reorganize', 'simplify', 'extract', 'rename', 'move', 'split'}
TEST_KEYWORDS = {'test', 'tests', 'testing', 'spec', 'coverage'}


# A caller-forced branch prefix: a short slug, never option-like.
_PREFIX_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$')


def infer_prefix(msg: str) -> str:
    """Infer a conventional branch prefix from message keywords."""
    words = set(msg.lower().split())
    if words & FIX_KEYWORDS:
        return 'fix'
    if words & REFACTOR_KEYWORDS:
        return 'refactor'
    if words & CHORE_KEYWORDS:
        return 'chore'
    if words & DOCS_KEYWORDS:
        return 'docs'
    if words & TEST_KEYWORDS:
        return 'test'
    return 'feat'


# Linear on any input: the composer runs the same rule on Send, whatever was
# pasted.
_PRIVATE_WORD_RE = re.compile(
    r'[@/\\]|\d{1,3}(?:\.\d{1,3}){3}'
    r'|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
    r'|(?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2}',
    re.ASCII | re.IGNORECASE,
)
_ALNUM_RUN_RE = re.compile(r'[A-Za-z0-9]+', re.ASCII)
_HEX_COLON_RUN_RE = re.compile(r'[0-9a-f:]+', re.ASCII | re.IGNORECASE)
_WORD_RE = re.compile(r'\S+')
_QUOTES = set("'\"`“”‘’")
# A file name ("Severance.xlsx", "Résumé.pdf"): private when quoted, where it can hold spaces.
_FILE_NAME_RE = re.compile(r'[^.]\.[A-Za-z][A-Za-z0-9]{0,7}(?![A-Za-z0-9])')


def _is_ascii_char(text: str, i: int, letters_only: bool = False) -> bool:
    """An ASCII letter (or digit, unless ``letters_only``) at ``i``; outside the text is not."""
    if not 0 <= i < len(text) or not text[i].isascii():
        return False
    return text[i].isalpha() if letters_only else text[i].isalnum()


def _is_private_word(word: str) -> bool:
    """An email, path or URL, IPv4, IPv6 or MAC address, or key/ID (16+ letters
    and digits unbroken with a digit among them, or a UUID): not the task."""
    if _PRIVATE_WORD_RE.search(word) or any(
        len(run) >= 16 and any(c.isdigit() for c in run) for run in _ALNUM_RUN_RE.findall(word)
    ):
        return True
    # IPv6: within a run of hex digits and colons, groups that form an
    # address ("[fd12::42]:22", "fe80::1%eth0", "ipv6:fd12::42"). The groups
    # touch no other ASCII letter or digit unless a colon divides them
    # ("ip:"), and hold a digit or three groups ("[::1]:8080", "fd12::"), so "std::path",
    # "Http2::Frame", "ui::face::fade" and "12:34:56" are not addresses.
    for m in _HEX_COLON_RUN_RE.finditer(word):
        groups = m.group().split(':')
        open_left = not _is_ascii_char(word, m.start() - 1)
        open_right = not _is_ascii_char(word, m.end())
        # "[fdab::]:8080": a bracketed address needs no digit.
        bracketed = word[m.start() - 1:m.start()] == '[' and word[m.end():m.end() + 1] == ']'
        for i, first in enumerate(groups):
            # An address starts with a group or with "::".
            if (len(first) > 4 or (i == 0 and not open_left)
                    or (first == '' and (i + 1 >= len(groups) or groups[i + 1] != ''))):
                continue
            span = first
            for j in range(i + 1, min(len(groups), i + 10)):
                if len(groups[j]) > 4:
                    break
                span += ':' + groups[j]
                if ':::' in span or span.count('::') > 1:
                    break
                # ...and ends with a group or with "::".
                if groups[j] == '' and groups[j - 1] != '':
                    continue
                n = _ipv6_groups(span)
                whole = bracketed and i == 0 and j == len(groups) - 1
                if (n >= 1 and (whole or n >= 3 or any(c.isdigit() for c in span))
                        and (j < len(groups) - 1 or open_right)):
                    return True
    return False


def _ipv6_groups(span: str) -> int:
    """How many groups ``span`` (hex digits and colons) has as an IPv6 address; 0 if it is not one."""
    if ':::' in span or span.count('::') > 1:
        return 0
    if '::' in span:
        left, right = span.split('::')
        parts = (left.split(':') if left else []) + (right.split(':') if right else [])
        if len(parts) > 7:
            return 0
    else:
        parts = span.split(':')
        if len(parts) != 8:
            return 0
    return len(parts) if all(1 <= len(p) <= 4 for p in parts) else 0


def _is_quote(msg: str, i: int) -> bool:
    """A quote mark; an apostrophe between two letters ("Don't") is not one."""
    apostrophe = (msg[i] in "'’" and _is_ascii_char(msg, i - 1, letters_only=True)
                  and _is_ascii_char(msg, i + 1, letters_only=True))
    return msg[i] in _QUOTES and not apostrophe


def _before_private_text(msg: str) -> str:
    """The message before anything private. Branch names are public, so when
    the message holds a private word, the name comes only from the words before
    it, and before any quote mark earlier still: a quoted path can hold spaces
    ('C:\\Users\\me\\Secret Plans.txt'), and where such a quote closes cannot be
    told reliably. After a quote mark, a file name is private too
    ("Project Aurora Severance.xlsx")."""
    quote = next((i for i in range(len(msg)) if _is_quote(msg, i)), -1)
    first = next((m.start() for m in _WORD_RE.finditer(msg) if _is_private_word(m.group())
                  or (quote >= 0 and m.end() > quote and _FILE_NAME_RE.search(m.group()))), None)
    if first is None:
        return msg
    return msg[:quote if 0 <= quote < first else first]


def slugify_branch(msg: str, prefix: str) -> str:
    """Extract meaningful words from message into a branch name.

    The web UI names a new chat's branch with a port of this
    (``generateBranchNameLocal`` in frontend/src/lib/api/git.ts); both pass
    ``frontend/src/lib/api/branch-slug-cases.json``. Branch names are public,
    so only the words before anything private are used.
    """
    import unicodedata
    # Rejoined with ASCII spaces: the ASCII step below would erase a Unicode
    # separator (U+2028) and glue its words together.
    msg = ' '.join(_before_private_text(msg).split())
    # Normalize unicode
    value = unicodedata.normalize('NFKD', msg).encode('ascii', 'ignore').decode('ascii')
    value = value.lower().strip()
    # Remove non-word chars (keep spaces and hyphens)
    value = re.sub(r'[^\w\s-]', '', value)
    # Filter out stop words, single-char words and the prefix itself
    # ("fix/login", not "fix/fix-login"); take the first 5 meaningful words
    words = [w for w in value.split() if len(w) > 1 and w not in STOP_WORDS and w != prefix][:5]
    slug = '-'.join(words)
    # Truncate and clean
    slug = slug[:50].rstrip('-')
    return f"{prefix}/{slug}" if slug else f"{prefix}/auto-{int(time.time())}"


# =============================================================================
# Shared Generation Helpers
# =============================================================================
# The core generation logic lives here so both the HTTP endpoints below and the
# server-side finish/ship orchestrator (app/api/git_operations.py) share a
# single source of truth for prompts and output cleanup — no HTTP self-calls.

# Untracked paths named in the commit-message prompt (beyond this, a count).
_MAX_UNTRACKED_LISTED = 50


async def generate_commit_message_for_dir(
    working_dir: str, include_unstaged: bool = True, model: Optional[str] = None
) -> str:
    """Generate a commit message from the working directory's diff.

    Raises HTTPException(400) when the directory is not a git repository or has
    no changes to describe.
    """
    from app.api.generation import generate_with_claude

    t_start = time.perf_counter()
    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    t_diff_start = time.perf_counter()
    diff_text = await run_git(
        git_service.get_diff_text, working_dir, include_unstaged=include_unstaged
    )
    # `git diff` never shows untracked files, yet include_unstaged commits
    # them (stage "."). Name them so a tree of only new files still gets a
    # message instead of a 400, and the message can mention them.
    if include_unstaged:
        status_data = await run_git(git_service.get_status, working_dir)
        untracked = list((status_data or {}).get("untracked") or [])
        if untracked:
            listing = "\n".join(f"new file: {path}" for path in untracked[:_MAX_UNTRACKED_LISTED])
            if len(untracked) > _MAX_UNTRACKED_LISTED:
                listing += f"\n... and {len(untracked) - _MAX_UNTRACKED_LISTED} more new files"
            diff_text = f"{diff_text}\n\n{listing}" if diff_text.strip() else listing
    t_diff_ms = (time.perf_counter() - t_diff_start) * 1000
    if not diff_text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No changes to generate a commit message for"
        )

    prompt = f"""Based on the following git diff, write a concise commit message.
Use conventional commit format (e.g., "feat:", "fix:", "refactor:", "docs:", "chore:", "perf:", "style:", "test:").
The first line should be under 72 characters.
If the change is complex, add a blank line followed by bullet points covering all significant changes.
Return ONLY the commit message text, nothing else.

<diff>
{diff_text}
</diff>"""

    # Use the request binding when supplied, otherwise the Settings default.
    t_ai_start = time.perf_counter()
    response_text = (
        await generate_with_claude(prompt, model)
        if model else await generate_with_claude(prompt)
    )
    t_ai_ms = (time.perf_counter() - t_ai_start) * 1000

    # Clean up: remove any markdown code blocks the model may have wrapped around the message
    message = response_text.strip()
    if message.startswith("```"):
        lines = message.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        message = "\n".join(lines).strip()

    t_total_ms = (time.perf_counter() - t_start) * 1000
    logger.info(
        f"[ship-it-timing] generate-commit-message "
        f"total={t_total_ms:.0f}ms diff_fetch={t_diff_ms:.0f}ms "
        f"ai_call={t_ai_ms:.0f}ms diff_bytes={len(diff_text)}"
    )

    return message


async def generate_pr_description_for_dir(
    working_dir: str, base_branch: str = "main", model: Optional[str] = None
) -> tuple[str, str]:
    """Generate a ``(title, body)`` PR description from the branch's commits.

    Raises HTTPException(400) when the directory is not a git repository or has
    no commits ahead of the base branch.
    """
    from app.api.generation import generate_with_claude, extract_json_from_response

    t_start = time.perf_counter()
    if not await run_git(git_service.is_git_repo, working_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project is not a git repository"
        )

    t_log_start = time.perf_counter()
    commit_log, diff_stat = await run_git(
        git_service.get_branch_log, working_dir, base_branch=base_branch
    )
    t_log_ms = (time.perf_counter() - t_log_start) * 1000

    if not commit_log.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No commits found ahead of the base branch"
        )

    prompt = f"""Based on the following git commits and change summary, generate a pull request title and description.
Return a JSON object with "title" and "body" keys.

The title should be concise (under 72 characters) and descriptive.
The body should have a "## Summary" section with bullet points describing what changed and why. Include as many bullet points as needed to cover all significant changes.

<commits>
{commit_log}
</commits>

<changes>
{diff_stat}
</changes>

Return ONLY the JSON object, no markdown code blocks or explanation."""

    # Use the request binding when supplied, otherwise the Settings default.
    t_ai_start = time.perf_counter()
    response_text = (
        await generate_with_claude(prompt, model)
        if model else await generate_with_claude(prompt)
    )
    t_ai_ms = (time.perf_counter() - t_ai_start) * 1000

    try:
        parsed = extract_json_from_response(response_text)
        title = parsed.get("title", "").strip()
        pr_body = parsed.get("body", "").strip()
    except (ValueError, KeyError) as e:
        logger.warning(f"Failed to parse AI PR description, using fallback: {e}")
        # Fallback: use first commit message as title
        first_line = commit_log.split("\n")[0] if commit_log else "Update"
        # Remove short SHA prefix if present
        title = " ".join(first_line.split()[1:]) if " " in first_line else first_line
        pr_body = ""

    if not title:
        first_line = commit_log.split("\n")[0] if commit_log else "Update"
        title = " ".join(first_line.split()[1:]) if " " in first_line else first_line

    t_total_ms = (time.perf_counter() - t_start) * 1000
    logger.info(
        f"[ship-it-timing] generate-pr-description "
        f"total={t_total_ms:.0f}ms branch_log={t_log_ms:.0f}ms "
        f"ai_call={t_ai_ms:.0f}ms log_bytes={len(commit_log)}"
    )

    return title, pr_body


# =============================================================================
# AI Generation Endpoints
# =============================================================================

@router.post("/generate-commit-message", response_model=GenerateCommitMessageResponse)
@session_git_action
async def generate_commit_message(
    request: Request,
    project_id: str,
    body: GenerateCommitMessageRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Generate a commit message using AI based on the current diff.

    When worktree_id is provided, generates message based on worktree's diff.
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)
    message = await generate_commit_message_for_dir(
        working_dir, body.include_unstaged, **({"model": body.model} if body.model else {})
    )
    return GenerateCommitMessageResponse(message=message)


@router.post("/generate-pr-description", response_model=GeneratePRDescriptionResponse)
@session_git_action
async def generate_pr_description(
    request: Request,
    project_id: str,
    body: GeneratePRDescriptionRequest,
    worktree_id: Optional[str] = None,
    session_id: Optional[str] = None,
    token: str = Depends(require_auth)
):
    """
    Generate a PR title and description using AI based on branch commits.

    When worktree_id is provided, generates description from worktree's branch.
    """
    check_project_access(request, project_id)
    working_dir = await get_working_dir_async(project_id, worktree_id, session_id)
    title, pr_body = await generate_pr_description_for_dir(
        working_dir, body.base_branch, **({"model": body.model} if body.model else {})
    )
    return GeneratePRDescriptionResponse(title=title, body=pr_body)


@router.post("/generate-branch-name")
async def generate_branch_name(
    request: Request,
    project_id: str,
    body: GenerateBranchNameRequest,
    token: str = Depends(require_auth)
):
    """
    Generate a git branch name from a user message using AI.

    Falls back to a simple slugification if AI generation fails.
    """
    from app.api.generation import generate_with_claude

    check_project_access(request, project_id)

    # The prefix is echoed into the prompt and the returned branch name, so an
    # arbitrary one ("--force", "x\" ignore the rules") must not get through:
    # anything but a plain slug is ignored and the prefix inferred instead.
    forced_prefix = body.prefix if body.prefix and _PREFIX_RE.match(body.prefix) else None
    fallback_prefix = forced_prefix or infer_prefix(body.message)

    try:
        prefix_instruction = (
            f'Use the prefix "{forced_prefix}/".'
            if forced_prefix
            else """Pick the prefix that fits the task:
  feat/ = new feature or enhancement
  fix/ = bug fix or correction
  refactor/ = restructuring code without changing behavior
  chore/ = maintenance, dependencies, CI, formatting
  docs/ = documentation
  test/ = adding or updating tests"""
        )

        prompt = f"""Find the core task in the chat message below and name a git branch for it.

Format: prefix/lowercase-words-with-hyphens, e.g. feat/add-dark-mode, fix/login-timeout, refactor/extract-auth-service
{prefix_instruction}

Rules:
- 3 to 5 words after the prefix, starting with an action verb (add, fix, update, remove, refactor, improve).
- At most 50 characters in total; only lowercase letters, digits and hyphens after the prefix.
- Keep it concise and true to what the user asked for; drop conversational filler.
- The name is public. Leave out anything personal or private: device or host names, people's names, emails, IP addresses, file paths, codes, keys, tokens, IDs, or anything else that should not appear in a public repository. Describe the task in general words instead.

Message: "{body.message[:500]}"

Reply with the branch name only."""

        # Use the Default AI profile's model (no explicit override).
        # Keeps the generation pool client reusable across all AI calls — any
        # explicit model override here would force a pool recycle if the default
        # model differs.
        #
        # Shorter-than-default budget: branch naming sits in front of an
        # interactive "create branch" flow and has a perfectly good non-AI
        # fallback (slugify_branch, below), so a slow/stuck leg should degrade
        # to the fallback in seconds rather than stall the UI for the full
        # generation default. Commit messages and PR descriptions keep the
        # default — they have no equivalent fallback.
        response_text = await generate_with_claude(prompt, timeout_seconds=45)
        branch_name = response_text.strip().strip('"').strip("'").strip('`')

        # Validate the generated name
        if not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9/_-]*$', branch_name) or len(branch_name) > 60:
            branch_name = slugify_branch(body.message, fallback_prefix)

        # If caller forced a prefix, ensure it's used
        if forced_prefix and not branch_name.startswith(f"{forced_prefix}/"):
            branch_name = f"{forced_prefix}/{branch_name.split('/', 1)[-1] if '/' in branch_name else branch_name}"

        display_name = branch_name.split('/', 1)[-1].replace('-', ' ').title() if '/' in branch_name else branch_name

        return GenerateBranchNameResponse(branch_name=branch_name, display_name=display_name)

    except Exception as e:
        logger.warning(f"AI branch name generation failed, using fallback: {e}")
        branch_name = slugify_branch(body.message, fallback_prefix)
        display_name = branch_name.split('/', 1)[-1].replace('-', ' ').title()
        return GenerateBranchNameResponse(branch_name=branch_name, display_name=display_name)
