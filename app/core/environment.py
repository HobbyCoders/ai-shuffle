"""
Environment setup, path resolution, and workspace configuration for Claude queries.

Contains functions for building environment variables, resolving credentials,
generating environment details blocks, and the default chat instructions.
"""

import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from fluid.tools.child_env import UNSET_ENV, scrub_child_env

from app.core import encryption
from app.core.config import ENV_FILE_PATH, ENV_FILE_REF_VAR, settings
from app.core.model_registry import resolve_provider_context_window
from app.core.platform import DeploymentMode
from app.db import database
from app.db.model_providers import ModelProviderRow

logger = logging.getLogger(__name__)


def _inject_model_params(env: Dict[str, str], env_var: str, setting_key: str) -> None:
    """Inject stored schema-driven params for a model as a JSON env var.

    The Node tool worker reads these (e.g. IMAGE_MODEL_PARAMS) and merges them
    into the fal payload, so uncurated models honor their configured params.
    """
    try:
        from app.api.settings_media import get_model_params
        params = get_model_params(setting_key)
        if params:
            env[env_var] = json.dumps(params)
    except Exception as e:  # noqa: BLE001 - param injection is best-effort
        logger.debug(f"Could not inject {env_var}: {e}")


# The built-in "Chat instructions": how the chat renders replies and how to
# link files so the file API (app.api.common.require_file_access) serves them.
# The owner can replace it in Settings; the stored key is still
# ``security_instructions`` (the setting's former name), kept so saved
# customisations keep working.
DEFAULT_SECURITY_INSTRUCTIONS = """
## Chat display
Use GitHub-flavored Markdown. Link or embed deliverables, never a bare filesystem path.

### What renders
Tables, task lists, strikethrough, `<details>`/`<summary>`, `<kbd>`, `<sub>`, `<sup>`, and fenced code with a language tag (```ts title="src/app.ts" also shows the file name). A single newline is a line break: do not hard-wrap. Math, Mermaid, footnotes, scripts and iframes do not render.

### Generated media
Embed every media URL a tool returns, copied verbatim, each on its own line: `![short description](URL)` for `image_url` and each of `images`, `[short description](URL)` for `video_url` and `audio_url`. Never guess URLs or paste base64.

### Files on disk
Use `/api/files/by-path?path=URL_ENCODED_FULL_PATH`: `![alt](URL)` for images, `[label](URL)` for links and inline video/audio. Encode the full absolute path with `urllib.parse.quote(path, safe="/")`: `C:\\a (1).png` becomes `C%3A%5Ca%20%281%29.png`.
- Share only existing files in a served root the viewer can access: the worker's workspace or a registered project/worktree. Browser screenshots at `…/tool-results/mcp-browser-blob-*.jpg` are served too.
- Never share scratch/temp/cache paths. Copy only the intended deliverable to a served root, verify the copy is accessible and link the copy. If access is unverified, say it's unavailable.
- Never copy or share secrets or credentials (`.env`, keys). Don't commit copies.

### HTML previews
Answer numbers that show a trend, comparison, breakdown or progress with a chart, not a Markdown table or prose alone: even a few bars read faster. Show any mockup, diagram, dashboard or interactive demo asked for. Call ShowPage for each. Plain answers, code changes, text comparisons and one or two numbers need no visual. If it needs a server, say so and give run steps. When asked for an .html file, write it and link it as above instead of calling ShowPage: the link already shows it inline.
"""

# The same section for a chat that is not offered ShowPage (its agent's tool
# list leaves it out) but can create files: a page is written to a file and
# linked, and with no tool description to carry them, the rules are stated here.
_SHOW_PAGE_SECTION = DEFAULT_SECURITY_INSTRUCTIONS[DEFAULT_SECURITY_INSTRUCTIONS.index("### HTML previews"):].strip()
_LINKED_PAGE_SECTION = """
### HTML previews
Answer numbers that show a trend, comparison, breakdown or progress with a chart, not a Markdown table or prose alone: even a few bars read faster. Show any mockup, diagram, dashboard or interactive demo asked for. Write one self-contained .html under 2 MiB and link it as above, outside code fences, once per file. It renders inline in your reply, but some readers get only your text: state the answer and its key numbers in a sentence or two, and do not repeat the rest as a table, screenshot or code block. Plain answers, code changes, text comparisons and one or two numbers need no visual. To revise it, write the same path and relink. The inline frame fits its content: no outer cards, page backgrounds, vh or 100% heights. Prefer theme CSS vars with standalone fallbacks: var(--foreground, #111), --background, --muted-foreground, --border, --primary, --chart-1 to --chart-5. It is sandboxed: inline CSS, JavaScript, SVG and data only, with system fonts; no external resources, sibling files, network requests, forms, popups or storage. If it needs a server, say so and give run steps.
""".strip()


def without_show_page(instructions: str, *, creates_files: bool) -> str:
    """``instructions`` for a chat with no ShowPage tool: link a page file, or
    no word of pages where it cannot create one. The owner's own text comes
    back as written unless it still holds the built-in section."""
    return instructions.replace(_SHOW_PAGE_SECTION, _LINKED_PAGE_SECTION if creates_files else "")


def get_security_instructions() -> str:
    """Get AI Shuffle's editable chat instructions (custom or default)."""
    custom_instructions = database.get_system_setting("security_instructions")
    return custom_instructions or DEFAULT_SECURITY_INSTRUCTIONS


def _is_git_repo(working_dir: str) -> bool:
    """Check if a directory is a git repository."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=5,
            env=scrub_child_env(),
        )
        return result.returncode == 0
    except Exception:
        return False


def _get_os_version() -> str:
    """Get the OS version string."""
    try:
        if sys.platform == "linux":
            return f"Linux {platform.release()}"
        elif sys.platform == "darwin":
            return f"macOS {platform.mac_ver()[0]}"
        elif sys.platform == "win32":
            return f"Windows {platform.release()}"
        else:
            return f"{sys.platform} {platform.release()}"
    except Exception:
        return sys.platform


def _get_decrypted_api_key(setting_name: str) -> Optional[str]:
    """
    Get an API key from the database and decrypt it if encrypted.

    Args:
        setting_name: The name of the setting (e.g., "openai_api_key")

    Returns:
        The decrypted API key, or None if not found or decryption fails
    """
    value = database.get_system_setting(setting_name)
    if not value:
        return None

    # Check if the value is encrypted
    if encryption.is_encrypted(value):
        if not encryption.is_encryption_ready():
            logger.warning(f"Cannot decrypt {setting_name}: encryption key not available")
            return None
        try:
            decrypted = encryption.decrypt_value(value)
            return decrypted
        except Exception as e:
            logger.error(f"Failed to decrypt {setting_name}: {e}")
            return None

    # Return plaintext value (for backwards compatibility during migration)
    return value


def _resolve_api_credential(
    credential_type: str,
    api_user_id: Optional[str] = None
) -> Optional[str]:
    """
    Resolve an API credential based on policy (user key vs admin fallback).

    Resolution order based on policy:
    1. If policy is 'user_provided' or 'optional': check user's credential first
    2. If not found and policy is 'admin_provided' or 'optional': use admin's key
    3. If not found: return None

    Args:
        credential_type: The credential type (e.g., "openai_api_key", "gemini_api_key")
        api_user_id: The API user ID (None for admin/local users)

    Returns:
        The resolved API key, or None if not available
    """
    return resolve_api_credential_with_policy(credential_type, api_user_id)[0]


def resolve_api_credential_with_policy(
    credential_type: str,
    api_user_id: Optional[str] = None
) -> tuple[Optional[str], str]:
    """``_resolve_api_credential`` plus the policy that decided it.

    Returns ``(key or None, policy)``. Routes that spend a key for an API user
    use the policy to explain a missing key (``user_provided`` means the user
    must store their own). Synchronous: call via ``run_sync`` from async code.
    """
    # Map credential types to admin settings
    admin_setting_map = {
        "fal_api_key": "fal_api_key",
        "github_pat": None  # No admin fallback for GitHub
    }

    if credential_type not in admin_setting_map:
        logger.warning(f"Unknown credential type: {credential_type}")
        return None, "user_provided"

    # Get per-user policy for this credential
    # Policies are always per-user, no global fallback
    # Default to "user_provided" if no policy exists (shouldn't happen for properly created users)
    policy_obj = None
    if api_user_id:
        policy_obj = database.get_user_credential_policy(api_user_id, credential_type)
    policy = policy_obj.get("policy", "user_provided") if policy_obj else "user_provided"

    resolved_key = None
    source = None

    # Try user's credential if applicable
    if api_user_id and policy in ["user_provided", "optional"]:
        user_cred = database.get_user_credential(api_user_id, credential_type)
        if user_cred:
            encrypted = user_cred.get("encrypted_value")
            if encrypted:
                if encryption.is_encrypted(encrypted) and encryption.is_encryption_ready():
                    try:
                        resolved_key = encryption.decrypt_value(encrypted)
                        source = "user"
                    except Exception as e:
                        logger.error(f"Failed to decrypt user credential {credential_type}: {e}")
                elif not encryption.is_encrypted(encrypted):
                    # Plaintext (shouldn't happen in production, but handle it)
                    resolved_key = encrypted
                    source = "user"

    # Try admin's key if applicable
    if not resolved_key and policy in ["admin_provided", "optional"]:
        admin_setting = admin_setting_map.get(credential_type)
        if admin_setting:
            resolved_key = _get_decrypted_api_key(admin_setting)
            if resolved_key:
                source = "admin"

    if resolved_key:
        logger.debug(f"Resolved {credential_type} from {source} (policy={policy})")
    elif policy == "user_provided":
        logger.debug(f"Credential {credential_type} not found - user must provide (policy={policy})")
    else:
        logger.debug(f"Credential {credential_type} not configured (policy={policy})")

    return resolved_key, policy


def _get_hook_tool_names(hooks: Optional[Dict[str, list]]) -> list:
    """
    Extract tool names from hook matchers.

    When we have hooks that handle specific tools (like AskUserQuestion),
    we need to know which tools to enable so the model can call them.
    The hook then intercepts and handles the tool call.

    Args:
        hooks: Dict of hook configurations (e.g., {"PreToolUse": [HookMatcher(...)]})

    Returns:
        List of tool names that have hooks configured
    """
    tools = []

    if not hooks:
        return tools

    # Check for PreToolUse hooks and extract tool names from matchers
    pre_tool_hooks = hooks.get("PreToolUse", [])
    for hook_matcher in pre_tool_hooks:
        if hasattr(hook_matcher, "matcher") and hook_matcher.matcher:
            # The matcher can be a tool name like "AskUserQuestion"
            # or a pattern like "Bash|Edit" - we add all parts
            tool_names = hook_matcher.matcher.split("|")
            for tool_name in tool_names:
                tool_name = tool_name.strip()
                if tool_name and tool_name not in tools:
                    tools.append(tool_name)
                    logger.debug(f"Found hooked tool: '{tool_name}'")

    return tools


def _build_extra_args(
    base_extra_args: Dict[str, Optional[str]],
    hooks: Optional[Dict[str, list]],
    deployment_mode: Optional["DeploymentMode"] = None,
) -> Dict[str, Optional[str]]:
    """
    Build extra_args dict, adding --allowed-tools for any hooked tools.

    When we have hooks that handle specific tools (like AskUserQuestion),
    we must pass them via --allowed-tools CLI flag so the model can call them.
    The SDK's allowed_tools option only filters existing tools, it doesn't add new ones.

    Args:
        base_extra_args: Base extra args from profile config
        hooks: Dict of hook configurations (e.g., {"PreToolUse": [HookMatcher(...)]})
        deployment_mode: Current deployment mode (LOCAL or DOCKER)

    Returns:
        Dict of extra args to pass to CLI
    """
    extra_args = dict(base_extra_args) if base_extra_args else {}

    # CLI debug output to stderr: opt-in only via LOG_LEVEL=DEBUG.
    # Previously this was always-on in Docker mode, but the Claude CLI
    # generates tens of thousands of debug lines per query during tool use.
    # Even with Python's log level filtering, every line still requires:
    # pipe read -> bytes decode -> string format -> callback -> logger check,
    # causing significant CPU overhead in production.
    if deployment_mode and deployment_mode != DeploymentMode.LOCAL:
        if settings.log_level.upper() == "DEBUG" and "debug-to-stderr" not in extra_args:
            extra_args["debug-to-stderr"] = None
            # NOTE (SDK 0.1.65): the transport no longer *detects* this flag to
            # decide whether to pipe stderr — piping is now controlled solely
            # by whether a ``stderr=`` callback is registered on options (we
            # always register one via ``hook_service.stderr_callback``). We
            # still pass the flag because the CLI uses it to raise its own
            # log verbosity; it will be removed from the CLI in a future
            # release, at which point this block should be deleted.
            logger.debug("Added --debug-to-stderr for Docker CLI diagnostics (LOG_LEVEL=DEBUG)")

    # Get tool names from hooks
    hook_tools = _get_hook_tool_names(hooks)

    if hook_tools:
        # Merge with any existing allowed-tools
        existing = extra_args.get("allowed-tools", "")
        existing_tools = [t.strip() for t in existing.split(",") if t.strip()] if existing else []

        # Add hook tools that aren't already in the list
        for tool in hook_tools:
            if tool not in existing_tools:
                existing_tools.append(tool)
                logger.debug(f"Adding '{tool}' to --allowed-tools (required for hook handler)")

        if existing_tools:
            extra_args["allowed-tools"] = ",".join(existing_tools)

    return extra_args


class ProviderConfigError(ValueError):
    """A session references a model provider that cannot be applied — the
    provider row is missing, disabled, or its stored auth token can't be
    decrypted (encryption not ready / corrupt blob).

    Subclasses ``ValueError`` deliberately: the query engines already convert a
    ``ValueError`` raised out of ``build_options_from_profile`` (via their
    ``except (WorktreeUnavailableError, ValueError)`` guards) into a
    user-visible spawn/config error event. Reusing that channel means a
    misconfigured provider surfaces as a clear error instead of an opaque
    subprocess failure — and we NEVER silently fall back to native
    Anthropic (which would leak the prompt to / bill the wrong upstream).
    """


class ProviderTurnRefused(ProviderConfigError):
    """A rule the owner controls refused this run (for example the
    Antigravity guard on a personal Google sign-in). Expected, not a fault:
    callers log it without a traceback and show the message, which says what
    to change."""


class ClaudeCloudSetupError(ProviderConfigError):
    """Cloud mode is on but the CLI environment for the saved method could not
    be prepared (a disk or database error, an unwritable key file). The run
    fails with this; it never continues on the host's own credentials."""

    MESSAGE = (
        "Claude could not start: the cloud provider or gateway settings could not be "
        "prepared on this worker, and no other credential is used in their place. "
        "Try again; if it keeps failing, save the method again in Settings > Providers."
    )

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


def inject_claude_code_auth(
    env: Dict[str, str], provider_id: Optional[str] = None, *, sign_in: Any = None
) -> Dict[str, str]:
    """Wire the Claude Code credential of the ACTIVE auth mode into a spawn env.

    The owner chooses the mode (``app.core.claude_auth_mode``) in Settings or
    through an explicit built-in cloud/gateway worker-environment configuration:

    - ``subscription`` (also the CLI's mode when the owner chose API key
      mode: the stored key runs on the native Claude API provider,
      :mod:`app.core.claude_api_provider`, and never reaches the CLI): no
      credential is injected, and any
      ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` from the host or the
      profile env is kept away, so the CLI runs on the sign-in the user
      completed with ``claude auth login``. With a saved sign-in active, only
      ``CLAUDE_CONFIG_DIR`` is set to its folder (see below). The CLI's own
      credential files are never read or touched here.
    - ``cloud``: the owner's chosen cloud provider or gateway
      (``app.core.claude_cloud_auth``). Every ``AWS_``, ``GOOGLE_``,
      ``AZURE_``, ``ANTHROPIC_`` and provider-switch variable, plus
      ``CLAUDE_CODE_OAUTH_TOKEN`` and ``NODE_TLS_REJECT_UNAUTHORIZED``, is
      removed from the host and profile env, then only the chosen method's
      allowlisted values are set, from selected Settings or the worker env.
      With neither configuration, the credential gate refuses. When the values cannot be prepared,
      :class:`ClaudeCloudSetupError` is raised (the host names are already
      marked for removal), so the run fails instead of falling back.
    - ``off``: Claude is turned off. Nothing is injected (not even the saved
      sign-in folder) and every Anthropic credential variable (``ANTHROPIC_API_KEY``, ``ANTHROPIC_AUTH_TOKEN``,
      ``CLAUDE_CODE_OAUTH_TOKEN``) is kept away; the credential gate refuses
      the turn before a CLI starts, so this only guards a spawn that slipped
      past it.

    Inherited host variables are removed through fluid's
    ``FLUID_CHILD_ENV_UNSET`` marker, which the delegated loop honors and never
    passes on.

    In subscription mode the CLI runs in the local folder for the selected
    sign-in (``CLAUDE_CONFIG_DIR``, :mod:`app.core.claude_subscriptions`). An
    explicit selection with no matching local sign-in refuses the launch.
    ``sign_in`` is the check this same turn made moments ago
    (``claude_subscriptions.TurnCheck``): it stands in for asking the CLI again
    only while the selection and the sign-in's files are unchanged.

    When ``provider_id`` is truthy the session targets a non-Anthropic model
    provider: ``apply_provider_env`` owns auth for those spawns (provider token
    plus an explicitly empty ``ANTHROPIC_API_KEY``), so nothing happens here.
    Returns the same dict for convenience.
    """
    if provider_id:
        return env
    from fluid.tools.child_env import UNSET_ENV

    from app.core import claude_auth_mode, claude_cli_home, claude_cloud_auth, claude_subscriptions, credential_gate

    # The saved key is the separate "Claude API" provider
    # (app.core.claude_api_provider) and never reaches the CLI.
    mode, choice = claude_auth_mode.runtime_choice()
    target = (claude_subscriptions.shared_target(choice, read_choice=False)
              if mode == claude_auth_mode.MODE_SUBSCRIPTION else None)
    enforced = choice is not None or target is not None
    if enforced and mode == claude_auth_mode.MODE_OFF:
        raise ProviderTurnRefused(credential_gate.OFF_MESSAGE)
    if mode == claude_auth_mode.MODE_SUBSCRIPTION:
        try:
            # Do not let a profile override the folder we verified.
            if target is not None:
                claude_cli_home.bind_sign_in(
                    env, claude_subscriptions.verified_home_env(target, check=sign_in), overlay=True,
                )
            else:
                env.update(claude_subscriptions.legacy_home_env())
        except claude_subscriptions.SubscriptionError as exc:
            raise ProviderTurnRefused(str(exc)) from None
    unset = claude_auth_mode.SUBSCRIPTION_UNSET
    if enforced and mode == claude_auth_mode.MODE_SUBSCRIPTION:
        # Host or profile OAuth, gateway URLs and cloud selectors cannot win.
        unset = (*claude_auth_mode.OFF_UNSET, *claude_cloud_auth.host_names_to_unset(),
                 *(n for n in env if claude_cloud_auth.is_cloud_unset_name(n)))
        for name in unset:
            env.pop(name, None)
    if mode == claude_auth_mode.MODE_OFF:
        unset = claude_auth_mode.OFF_UNSET
    elif mode == claude_auth_mode.MODE_CLOUD:
        # Every method's variables and every other Claude credential go,
        # whether they came from the host or the profile; then only the
        # chosen method's allowlisted owner configuration is put back.
        # The removal marker is set first, so even a caller that swallows the
        # error below cannot hand the CLI the host's own credentials.
        unset = tuple(claude_cloud_auth.host_names_to_unset())
        for name in [n for n in env if claude_cloud_auth.is_cloud_unset_name(n)]:
            env.pop(name, None)
        existing = [n for n in (env.get(UNSET_ENV) or "").split(",") if n.strip()]
        env[UNSET_ENV] = ",".join(dict.fromkeys(existing + list(unset)))
        try:
            cloud_env = claude_cloud_auth.env_for_cli()
        except Exception as exc:  # noqa: BLE001 — fail the run, never fall back
            logger.warning("Claude cloud provider settings could not be prepared for the CLI (%s); "
                           "refusing the run", type(exc).__name__)
            raise ClaudeCloudSetupError() from None
        env.update(cloud_env)
        return env
    for name in unset:
        env.pop(name, None)
    existing = [n for n in (env.get(UNSET_ENV) or "").split(",") if n.strip()]
    env[UNSET_ENV] = ",".join(dict.fromkeys(existing + list(unset)))
    return env


# Context limits for the delegated Claude Code CLI (checked against 2.1.323).
# Every tool result stays in the chat until compaction, and the CLI's defaults
# (30,000 characters of Bash output inline, 25,000 tokens of MCP output) fill a
# 200k window fast. Bash output past the cap is saved to a file and the model
# gets a short preview and the path. Auto-memory is Claude Code's own
# MEMORY.md under ~/.claude/projects, loaded on top of the app's "# Memory"
# snapshot; turning it off leaves CLAUDE.md and AGENTS.md loading and leaves
# the files on disk alone.
DELEGATED_CLI_ENV_DEFAULTS: Dict[str, str] = {
    "BASH_MAX_OUTPUT_LENGTH": "12000",
    "MAX_MCP_OUTPUT_TOKENS": "8000",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}


def apply_delegated_cli_limits(
    env: Dict[str, str], inherited: Optional[Mapping[str, str]] = None
) -> Dict[str, str]:
    """Add :data:`DELEGATED_CLI_ENV_DEFAULTS` to a delegated CLI's spawn env.

    A default is added only when neither the overlay (a profile or provider
    value) nor the worker's own environment (``inherited``, os.environ by
    default) sets the variable, so an owner can still raise a cap for one
    agent or for the whole worker. An inherited value the overlay drops via
    ``FLUID_CHILD_ENV_UNSET`` never reaches the CLI, so it does not count.
    """
    source = os.environ if inherited is None else inherited
    unset = {name.strip().upper() for name in str(env.get(UNSET_ENV) or "").split(",")}
    for key, value in DELEGATED_CLI_ENV_DEFAULTS.items():
        if key in env or (key in source and key not in unset):
            continue
        env[key] = value
    return env


# Native legs with no explicit user choice set NO context-window env and
# inherit the CLI's own per-model defaults. An explicit per-session window from
# the composer uses the helper below and is deliberately authoritative over
# profile/provider defaults.


# The doubled local blocking limit (``CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE`` =
# 2 x the window), by Claude Code version. The CLI refuses a request before
# sending it ("Prompt is too long") once its LOCAL token estimate reaches the
# blocking limit, and that same guard stops the reactive compaction request
# that could rescue the turn. What each version does:
#
# * up to the 2.1.2xx line (PR 752/759, 2026-07): the estimate is ~3 chars a
#   token, against ~4 for prose in o200k, so a prompt that really fits a
#   provider's window is overestimated by about a third and blocked;
# * 2.1.312 (read from the bundle, 2026-10): the limit is the model window
#   less min(max output, a cap), on an estimate that uses the model's
#   bytes-per-token. A model id the CLI does not recognise (every provider-
#   routed or pinned window) gets the default ratio and a window that is our
#   pin, so the overestimate and the block remain.
#
# No CLI is known that sizes the guard on the provider's own count, so every
# version gets the lift. When one does, set ``BLOCKING_LIMIT_LIFT_UNTIL`` to
# that version: CLIs at or above it (when the app knows the installed
# version) get no override and keep their own guard. An unknown version keeps
# the lift, the behaviour every CLI to date needs.
BLOCKING_LIMIT_LIFT_UNTIL: Optional[str] = None
_CLI_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _cli_version_key(text: Optional[str]) -> Optional[Tuple[int, int, int]]:
    match = _CLI_VERSION_RE.search(text or "")
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def blocking_limit_lift_needed(cli_version: Optional[str] = None) -> bool:
    """Whether this Claude Code CLI needs the doubled blocking limit (see
    ``BLOCKING_LIMIT_LIFT_UNTIL``). ``cli_version`` defaults to the version
    the app last probed; an unknown version needs it."""
    until = _cli_version_key(BLOCKING_LIMIT_LIFT_UNTIL)
    if until is None:
        return True
    if cli_version is None:
        try:
            from app.core import claude_cli_status

            cached = claude_cli_status.peek()
            cli_version = cached.cli_version if cached is not None else None
        except Exception:  # noqa: BLE001 — unknown keeps the lift
            cli_version = None
    have = _cli_version_key(cli_version)
    return have is None or have < until


def apply_context_window_override(
    env: Dict[str, str], context_window: int, *, cli_version: Optional[str] = None,
) -> None:
    """Pin a user-selected input window onto a spawn environment in place."""
    window = int(context_window)
    if window <= 0:
        raise ValueError("context_window must be a positive integer")
    # A raised Standard cap (say 400K) needs the long-context window to run,
    # just like Extended; only a window the default 200K holds can disable it.
    env["CLAUDE_CODE_DISABLE_1M_CONTEXT"] = "0" if window > 200_000 else "1"
    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(window)
    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(window)
    if blocking_limit_lift_needed(cli_version):
        env["CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE"] = str(window * 2)


def is_provider_servable(provider: Optional[ModelProviderRow]) -> bool:
    """Whether the app can serve a provider row as a first-class model source.

    True iff ``provider_type`` is one of ``openai`` / ``chatgpt`` / ``xai`` /
    ``grok`` / ``anthropic`` / ``openrouter`` (or ``auth_mode`` in
    ``chatgpt`` / ``grok``). It is the admission rule for cross-provider MODEL
    selection (``provider_agent.validate_provider_model``).

    A ``provider_type`` is admitted when it alone names a fluid client the native
    leg can drive (``provider.harness_adapter._provider_row_kind``):
    ``openai``/``chatgpt``/``xai``/``grok`` → OpenAI Responses, ``openrouter`` →
    ``OpenRouterClient``, ``anthropic`` → ``AnthropicClient`` (or the delegated
    CLI leg for a subscription ``auth_mode``).

    ``custom`` stays OUT on purpose: its leg depends on the row's ``api_dialect``
    plus a user-supplied ``base_url`` whose wire format the app cannot vouch for,
    so a worker bound to one can still 401 at connect. The ``auth_mode`` clause is
    the deliberate exception: such a row IS a subscription row wearing a
    different type, and its leg is known.
    """
    if not provider:
        return False
    ptype = provider.get("provider_type")
    auth_mode = provider.get("auth_mode")
    return (
        ptype in ("openai", "chatgpt", "xai", "grok", "anthropic", "openrouter", "kimi", "minimax", "opencode",
                  "google")
        or auth_mode in ("chatgpt", "grok")
    )


def _small_fast_model(provider: Optional[ModelProviderRow]) -> Optional[str]:
    """The STABLE provider-scoped small/fast model id, or None.

    Resolution chain (never the per-turn ``model``): the provider's
    ``small_fast_model`` → ``default_model`` → first curated model id.
    """
    if not provider:
        return None
    return (
        provider.get("small_fast_model")
        or provider.get("default_model")
        or _first_curated_model_id(provider)
    )


# Provider ``extra_env`` names a background work run (#2261) never passes on:
# variables that load code into, or change how, the process (and the
# processes it starts) runs: the dynamic loaders, interpreter start-up and
# option variables, shell start-up, path-search overrides and the config homes
# that decide which settings files load. A DENYLIST: ``extra_env`` is a free
# owner-written map (proxies, CA bundles, timeouts, custom headers...) with no
# fixed set of names the app writes, so an allowlist would break a provider
# that needs one to reach its endpoint. The run engine must tighten this
# against a real launch.
_WORK_RUN_ENV_DENIED_NAMES = frozenset({
    "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE",
    "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "PS4", "IFS",
    "CDPATH", "SHELL", "COMSPEC", "PATH", "PATHEXT", "LIBPATH", "SHLIB_PATH",
    "GCONV_PATH", "LOCPATH", "NLSPATH",
    "PERL5OPT", "PERL5LIB", "PERLLIB", "PERL5DB", "RUBYOPT", "RUBYLIB",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "CLAUDE_CONFIG_DIR", "CLAUDE_ENV_FILE", "CLAUDE_CODE_GIT_BASH_PATH",
})
_WORK_RUN_ENV_DENIED_PREFIXES = (
    "LD_", "DYLD_", "PYTHON", "BUN_", "BASH_FUNC_", "GIT_", "CLAUDE_CODE_SHELL",
)


def work_run_env_denied(name: Any) -> bool:
    """Whether a background work run drops provider ``extra_env`` var ``name``."""
    upper = str(name).upper()
    return upper in _WORK_RUN_ENV_DENIED_NAMES or upper.startswith(_WORK_RUN_ENV_DENIED_PREFIXES)


def apply_provider_env(
    env: Dict[str, str],
    provider_id: str,
    model: Optional[str],
    session_id: Optional[str] = None,
    *,
    work_run: bool = False,
) -> Dict[str, str]:
    """Overlay a non-Anthropic model-provider's env vars onto ``env`` (in place)
    so the Claude Code CLI talks to that provider's endpoint instead of
    api.anthropic.com. Returns the same dict for convenience.

    The row's ``extra_env_json`` is applied FIRST, then these forced values, so
    extra_env can never clobber the ``ANTHROPIC_API_KEY=""`` guard:

    - ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_AUTH_TOKEN`` — the provider endpoint
      (CLI appends ``/v1/messages``) and the decrypted key (``Authorization: Bearer``)
    - ``ANTHROPIC_API_KEY=""`` — MUST be explicitly empty to block an Anthropic fallback
    - ``CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`` / ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC``
      / ``CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK`` — mitigations for non-Anthropic upstreams
    - ``CLAUDE_CODE_MAX_OUTPUT_TOKENS`` when the row sets one
    - ``AIH_GATEWAY_TRANSLATED_MAIN=1`` on a translated row, which
      ``hook_service.attach_hooks_to_options`` reads to register the Agent-arg-strip hook
    - ``ANTHROPIC_SMALL_FAST_MODEL`` — a STABLE provider-scoped id (``_small_fast_model``)

    The context-window vars are ``setdefault`` (a profile/user/extra_env value
    wins) and pinned to the window resolved FOR ``model`` by
    ``model_registry.resolve_provider_context_window``; see the inline comments.
    With no known window, none is set and the CLI defaults apply.

    ``work_run``: a background work run's spawn. The row's ``extra_env`` then
    loses every variable :func:`work_run_env_denied` names; the rest, and
    every forced value below, apply as for any session.

    Translated rows (``provider_type`` openai/chatgpt/xai/grok or ``auth_mode``
    chatgpt/grok) do not speak the Anthropic wire protocol: the fluid native leg
    serves them and resolves their credentials through ``fluid_credentials``, not
    the CLI env, so ``ANTHROPIC_AUTH_TOKEN`` stays blank.

    Fail-closed: a missing/disabled provider, or a token that cannot be decrypted,
    raises :class:`ProviderConfigError`; we NEVER silently fall back to native
    Anthropic. On the direct path a row with NO stored token is allowed only with
    a ``base_url`` (an unauthenticated self-hosted endpoint). ``session_id`` does
    not affect the overlay.
    """
    provider = database.resolve_model_provider(provider_id, include_token=True)
    if not provider:
        raise ProviderConfigError(
            f"Model provider '{provider_id}' is not configured (it may have been "
            f"deleted). Update the profile to pick an available model."
        )
    if not provider.get("enabled"):
        raise ProviderConfigError(
            f"Model provider '{provider.get('name') or provider_id}' is disabled. "
            f"Re-enable it in Settings or pick a different model."
        )

    # A Codex/OpenAI-subscription provider does NOT speak the Anthropic wire
    # protocol. Its session is served by the fluid harness's NATIVE
    # openai_responses leg, which resolves the row's real credentials itself
    # (decrypted API key, or the Codex OAuth bundle) — so nothing usable, and no
    # secret, goes into the CLI env here. openrouter/custom/anthropic take the
    # direct-decrypted-token path below (they are Anthropic-compatible endpoints).
    provider_type = provider.get("provider_type")
    auth_mode = provider.get("auth_mode")
    # Google Antigravity runs Google's own agent over ACP, whose process env
    # and credentials app.core.antigravity builds; nothing here reaches it. A
    # Google sign-in row legitimately stores neither a token nor a URL.
    if provider_type == "antigravity":
        return env
    is_translated = (
        provider_type in ("openai", "chatgpt", "xai", "grok")
        or auth_mode in ("chatgpt", "grok")
    )

    if is_translated:
        # NOTE: deliberately NOT subject to the "neither token nor base_url"
        # guard below — a ChatGPT-subscription row legitimately carries neither
        # (its credentials live in the Codex token bundle), and raising here
        # would make every Codex session unspawnable.
        base_url = provider.get("base_url") or ""
        token = ""
    else:
        base_url = provider.get("base_url")
        raw_token = provider.get("auth_token")

        # Resolve the auth token. A stored token must be decryptable; a provider
        # with NO token is allowed only when a base_url is configured
        # (unauthenticated self-hosted gateway) — never a native-Anthropic
        # fallback.
        if raw_token:
            if encryption.is_encrypted(raw_token):
                if not encryption.is_encryption_ready():
                    raise ProviderConfigError(
                        f"Cannot decrypt the auth token for model provider "
                        f"'{provider.get('name') or provider_id}' — the encryption key "
                        f"is not available (admin must be logged in). Refusing to spawn."
                    )
                try:
                    token = encryption.decrypt_value(raw_token)
                except Exception as e:  # noqa: BLE001 — surfaced as a config error
                    raise ProviderConfigError(
                        f"Failed to decrypt the auth token for model provider "
                        f"'{provider.get('name') or provider_id}': {e}"
                    ) from e
            else:
                # Plaintext (migration compatibility) — pass through.
                token = raw_token
        else:
            if not base_url:
                raise ProviderConfigError(
                    f"Model provider '{provider.get('name') or provider_id}' has neither "
                    f"an auth token nor a base URL configured — nothing to route to."
                )
            token = ""  # unauthenticated self-hosted gateway

    # extra_env FIRST so the forced guard values below can never be clobbered.
    extra_env = provider.get("extra_env_json") or {}
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if work_run and work_run_env_denied(k):
                continue
            env[str(k)] = str(v)

    # Forced overlay values LAST (extra_env cannot override these).
    env["ANTHROPIC_BASE_URL"] = base_url or ""
    env["ANTHROPIC_AUTH_TOKEN"] = token
    env["ANTHROPIC_API_KEY"] = ""  # explicit empty → blocks the Anthropic fallback
    env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    env["CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK"] = "1"

    # A translated (Responses-coerced) main forces the CLI to fill every Agent-tool
    # property on every call. This marker wires the downstream PreToolUse hook
    # (via attach_hooks_to_options) that strips the grammar-coerced Agent-tool
    # `model`/`isolation` args so stamped-frontmatter subagent pins survive.
    if is_translated:
        env["AIH_GATEWAY_TRANSLATED_MAIN"] = "1"

    max_output = provider.get("max_output_tokens")
    if max_output:
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_output)

    # Context-window safety pins so a provider-routed session NEVER lets the CLI
    # self-derive an auto-compact window off an unrecognized model id (e.g.
    # ``gpt-5.x-codex``) and autocompact immediately. The pins apply to ALL
    # provider modes because every one of them faces the same risk:
    #   - translated (codex/openai): the upstream model id is foreign, so the CLI
    #     cannot recognize it — pinning is exactly the fix.
    #   - anthropic_passthrough (anthropic main + foreign legs): the id is a real
    #     ``claude-*`` id the CLI knows, so pinning is harmless.
    #   - direct openrouter/custom: same non-Anthropic-upstream risk.
    # The window is resolved FOR THE SELECTED MODEL (its own ``models_json``
    # entry → the preset roster → the row's column) via the shared
    # ``resolve_provider_context_window`` — the same resolution the registry
    # payload shows the UI. The raw row column is one number shared by every
    # model on the row, so it would pin a 1M model down to the row's value.
    # ``setdefault`` throughout so an explicit profile/user/extra_env value still
    # wins (preset-wins parity with the native path).
    #
    # CAVEAT: the CLI applies the ``env`` block of the user's own
    # ``~/.claude/settings.json`` (via ``--setting-sources=user,...``) over its
    # process env at startup, so a ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` there
    # silently clobbers these pins INSIDE the child — the spawn overlay can be
    # correct and the session still dies with "Prompt is too long". If a
    # provider session compacts/errors near 200k despite a larger
    # context_window, check that file first. The delegated leg now checks the
    # window the CLI reports after it starts and puts a "context window
    # mismatch" note on the session when a setting overrode the pin (#754).
    context_window = resolve_provider_context_window(provider, model)
    if context_window:
        # A window is known for THIS model — that value is AUTHORITATIVE for
        # every window var, including the 1M gate.
        cw = int(context_window)
        env.setdefault(
            "CLAUDE_CODE_DISABLE_1M_CONTEXT", "0" if cw >= 1_000_000 else "1"
        )

        # Pin the auto-compact trigger to the row's EXACT window — no ≥100k
        # floor (inflating a small real window would delay compaction past the
        # point where requests already overflow upstream) and no hardcoded
        # fallback (forcing one universal compaction threshold is wrong across
        # providers with different windows).
        env.setdefault("CLAUDE_CODE_AUTO_COMPACT_WINDOW", str(cw))

        # The CLI's own max-context-window resolver hardcodes 200000 for any
        # model id that doesn't start with "claude-" (which every
        # provider-routed/translated id is) UNLESS CLAUDE_CODE_MAX_CONTEXT_TOKENS
        # is set — and it clamps CLAUDE_CODE_AUTO_COMPACT_WINDOW to whatever it
        # believes that max is. So without this key, a >200k provider
        # context_window is silently truncated back to 200k and near-window
        # requests die with "Prompt is too long". Like the auto-compact pin
        # above, this is the TRUE window — never clamped or defaulted.
        env.setdefault("CLAUDE_CODE_MAX_CONTEXT_TOKENS", str(cw))
        # Even with the true window pinned above, the CLI's pre-flight
        # "Prompt is too long" guard uses a conservative local token
        # estimator (~3 chars/token vs o200k's ~4 for prose), so a turn
        # that REALLY fits the provider window can overshoot the local
        # estimate by ~33% and be hard-blocked before any request is sent
        # (e.g. the CLI's ``claude-api`` skill injects ~800k chars ≈ 200k
        # real tokens, estimated locally as ~280k). The same
        # ceiling also blocks the reactive-compaction request itself, so
        # autocompact can't rescue the turn either. Lift the local ceiling
        # to 2x the window: the local estimate is protecting against an
        # overflow the UPSTREAM already rejects cleanly, so it adds
        # nothing here — it only misfires.
        # Autocompaction thresholds are unaffected (they key off
        # CLAUDE_CODE_AUTO_COMPACT_WINDOW above). Only for the CLI versions
        # that still guard on a local estimate (``BLOCKING_LIMIT_LIFT_UNTIL``).
        # The delegated leg reads the window the CLI really uses from its
        # first context-usage report and reports a mismatch (#754).
        if blocking_limit_lift_needed():
            env.setdefault("CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE", str(cw * 2))
    # No window known for this model (no per-model value, no preset, NULL row
    # column) → set NOTHING and leave every window var to the CLI's own
    # defaults. Forcing ``DISABLE_1M=1`` here would clamp a claude-* id on an
    # anthropic row (natively 1M) back to 200k.

    # Point the small/fast model at a model this provider serves. Fall back to
    # a STABLE provider-scoped value (never the per-turn `model`): a within-provider
    # composer model switch must not change this overlay key, or
    # requires_reconnect() forces a respawn that kills background subagents.
    small_fast = _small_fast_model(provider)
    if small_fast:
        env["ANTHROPIC_SMALL_FAST_MODEL"] = small_fast

    # CLAUDE_CODE_SUBAGENT_MODEL is intentionally not set: subagents take their
    # model from per-agent frontmatter, and an unstamped CLI Task subagent
    # inherits the main model.

    return env


def _first_curated_model_id(provider: ModelProviderRow) -> Optional[str]:
    """First curated model id from a provider row, or None.

    Defensive about the row shape: ``models_json`` is normally a parsed list of
    ``{id, label}`` dicts, but may arrive as a raw JSON string (or be absent).
    Reads the first entry's ``id`` without raising.
    """
    models = provider.get("models_json")
    if isinstance(models, str):
        try:
            models = json.loads(models)
        except Exception:
            return None
    if not isinstance(models, list) or not models:
        return None
    first = models[0]
    if isinstance(first, dict):
        model_id = first.get("id")
        return model_id if isinstance(model_id, str) and model_id else None
    return None


def _build_env_with_ai_tools(
    base_env: Optional[Dict[str, str]],
    ai_tools_config: Optional[Dict[str, Any]],
    api_user_id: Optional[str] = None,
    provider_id: Optional[str] = None,
) -> Dict[str, str]:
    """
    Build environment variables dict, injecting AI tool credentials when enabled.

    This allows the Claude CLI to execute scripts that use AI tools
    with the necessary API keys, without exposing them in the prompt.

    NEW DESIGN: Inject ALL available API keys so Claude can dynamically switch
    between providers without needing settings changes. The default provider/model
    is still set, but Claude can override per-request.

    CREDENTIAL RESOLUTION: When api_user_id is provided, credentials are resolved
    based on admin policy (admin_provided, user_provided, optional). This allows
    API users to use their own keys when required by policy.

    Args:
        base_env: Base environment variables from profile config
        ai_tools_config: Dict with individual tool toggles (e.g., {"image_generation": True})
        api_user_id: Optional API user ID for user-specific credential resolution

    Returns:
        Dict of environment variables to pass to Claude CLI
    """
    env = dict(base_env) if base_env else {}

    # Strip CLAUDECODE env var to prevent "nested session" detection when
    # the server is started from within a Claude Code session.  The SDK
    # merges os.environ with this dict, so setting it to empty overrides
    # the inherited value.
    env.pop("CLAUDECODE", None)
    env["CLAUDECODE"] = ""

    # ALWAYS-ON: positively attribute every spawned CLI subprocess to this
    # install. The boot-time stray-process sweep (app.core.startup_reconcile)
    # only terminates leftover CLI processes whose environment carries THIS
    # install's instance id — inherited env is the one marker that survives the
    # parent server dying, works on both Windows and Linux via psutil, and can
    # never match a process we didn't spawn.
    env["AI_SHUFFLE_MANAGED_BY"] = settings.effective_instance_id

    # ALWAYS-ON: point the subprocess at THIS process's config file by absolute
    # path. A session whose cwd is a git worktree has no `.env` of its own (it
    # is gitignored, so `git worktree add` never brings it across), and the
    # workaround agents reached for was copying the real one in — which put a
    # plaintext database password on disk in every worktree, one copy per
    # session, none of them cleaned up. A reference costs nothing, leaves no
    # copy, and keeps the secret out of the process environment: the child only
    # learns where the file is, and only if it can already read it.
    if ENV_FILE_PATH:
        env.setdefault(ENV_FILE_REF_VAR, ENV_FILE_PATH)

    # This environment is shared by tools, MCP servers and native sessions.
    # Claude credentials are added later, ONLY at the DelegatedLoop boundary.
    from fluid.tools.child_env import scrub_claude_auth_env

    env = scrub_claude_auth_env(env)

    # Browser automation is the ``browser`` STDIO MCP server
    # (app.core.builtin_mcp_servers); mcp_config threads its env
    # (``_BROWSER_ENV_KEYS``), so no browser env vars are set here.

    if not ai_tools_config:
        return env

    # Check if any AI tools are enabled
    any_image_tools = ai_tools_config.get("image_generation", False) or ai_tools_config.get("image_editing", False) or ai_tools_config.get("image_reference", False)
    any_video_tools = ai_tools_config.get("video_generation", False) or ai_tools_config.get("image_to_video", False) or ai_tools_config.get("video_extend", False)
    any_3d_tools = ai_tools_config.get("text_to_3d", False) or ai_tools_config.get("image_to_3d", False)
    any_audio_gen_tools = ai_tools_config.get("audio_generation", False) or ai_tools_config.get("audio_to_audio", False)
    any_audio_tools = ai_tools_config.get("tts", False) or ai_tools_config.get("stt", False) or any_audio_gen_tools

    if not any_image_tools and not any_video_tools and not any_3d_tools and not any_audio_tools:
        return env

    # Resolve fal.ai API key (single provider architecture). None while
    # fal.ai is off (Settings > Providers > fal.ai).
    from app.core import fal_credential

    fal_api_key = fal_credential.api_key(api_user_id)

    if fal_api_key:
        env["FAL_KEY"] = fal_api_key
        logger.debug("Injected FAL_KEY for fal.ai tools")

    # Set default provider/model from settings
    if any_image_tools:
        image_model = database.get_system_setting("image_model")
        image_edit_model = database.get_system_setting("image_edit_model")
        env["IMAGE_PROVIDER"] = "fal-ai"
        if image_model:
            env["IMAGE_MODEL"] = image_model
            logger.debug(f"Set default IMAGE_MODEL={image_model}")
        if image_edit_model:
            env["IMAGE_EDIT_MODEL"] = image_edit_model
            logger.debug(f"Set default IMAGE_EDIT_MODEL={image_edit_model}")
        image_aspect_ratio = database.get_system_setting("image_aspect_ratio")
        image_resolution = database.get_system_setting("image_resolution")
        if image_aspect_ratio:
            env["IMAGE_ASPECT_RATIO"] = image_aspect_ratio
        if image_resolution:
            env["IMAGE_RESOLUTION"] = image_resolution
        _inject_model_params(env, "IMAGE_MODEL_PARAMS", "image_model")
        _inject_model_params(env, "IMAGE_EDIT_MODEL_PARAMS", "image_edit_model")

    if any_video_tools:
        video_model = database.get_system_setting("video_model")
        i2v_model = database.get_system_setting("i2v_model")
        env["VIDEO_PROVIDER"] = "fal-ai"
        if video_model:
            env["VIDEO_MODEL"] = video_model
            logger.debug(f"Set default VIDEO_MODEL={video_model}")
        if i2v_model:
            env["I2V_MODEL"] = i2v_model
            logger.debug(f"Set default I2V_MODEL={i2v_model}")
        video_aspect_ratio = database.get_system_setting("video_aspect_ratio")
        video_duration = database.get_system_setting("video_duration")
        video_resolution = database.get_system_setting("video_resolution")
        if video_aspect_ratio:
            env["VIDEO_ASPECT_RATIO"] = video_aspect_ratio
        if video_duration:
            env["VIDEO_DURATION"] = video_duration
        if video_resolution:
            env["VIDEO_RESOLUTION"] = video_resolution
        _inject_model_params(env, "VIDEO_MODEL_PARAMS", "video_model")
        _inject_model_params(env, "I2V_MODEL_PARAMS", "i2v_model")

    if any_3d_tools:
        model3d_model = database.get_system_setting("model3d_model")
        image_to_3d_model = database.get_system_setting("image_to_3d_model")
        env["MODEL3D_PROVIDER"] = "fal-ai"
        if model3d_model:
            env["MODEL3D_MODEL"] = model3d_model
            logger.debug(f"Set default MODEL3D_MODEL={model3d_model}")
        if image_to_3d_model:
            env["IMAGE_TO_3D_MODEL"] = image_to_3d_model
            logger.debug(f"Set default IMAGE_TO_3D_MODEL={image_to_3d_model}")
        _inject_model_params(env, "MODEL3D_MODEL_PARAMS", "model3d_model")
        _inject_model_params(env, "IMAGE_TO_3D_MODEL_PARAMS", "image_to_3d_model")

    if any_audio_tools:
        tts_model = database.get_system_setting("tts_model")
        stt_model = database.get_system_setting("stt_model")
        if tts_model:
            env["TTS_MODEL"] = tts_model
        if stt_model:
            env["STT_MODEL"] = stt_model
        stt_language = database.get_system_setting("stt_language")
        if stt_language:
            env["STT_LANGUAGE"] = stt_language

    if any_audio_gen_tools:
        audio_model = database.get_system_setting("audio_model")
        audio_to_audio_model = database.get_system_setting("audio_to_audio_model")
        env["AUDIO_PROVIDER"] = "fal-ai"
        if audio_model:
            env["AUDIO_MODEL"] = audio_model
            logger.debug(f"Set default AUDIO_MODEL={audio_model}")
        if audio_to_audio_model:
            env["AUDIO_TO_AUDIO_MODEL"] = audio_to_audio_model
            logger.debug(f"Set default AUDIO_TO_AUDIO_MODEL={audio_to_audio_model}")
        _inject_model_params(env, "AUDIO_MODEL_PARAMS", "audio_model")
        _inject_model_params(env, "AUDIO_TO_AUDIO_MODEL_PARAMS", "audio_to_audio_model")

    return env


#: Appended after the placement line when the session executes on a shared
#: runner (or inside a container). One session spent nine minutes and a user
#: interruption starting the app inside the runner and pointing the browser
#: tool at its loopback address; nothing in the prompt said where it was.
PLACEMENT_RUNNER_NOTE = (
    "The app instance the user is looking at is a separate, already-running "
    "process — not one you can start here, and localhost here is not the "
    "browser tool's localhost. Do not treat an app you launch here as live "
    "verification: verify through the browser tool against the user's "
    "instance, a real-provider probe, or an end-to-end test that drives the "
    "producing path."
)


def _placement_lines(placement_where: Optional[str]) -> list:
    """The ``Runtime placement:`` line (plus the shared-runner note), or none.

    ``placement_where`` is ``sessions.placement["where"]`` — ``runner:<id>``
    for a pinned session, ``anywhere``/a capability token for an elected one,
    empty/None for the local lane. The note rides along for a ``runner:`` pin
    and for any session that finds itself inside a container, which are the
    two shapes where "just run the app and look at it" quietly verifies the
    wrong process.
    """
    where = (placement_where or "").strip()
    shared = where.startswith("runner:") or _in_container()
    if not where and not shared:
        return []
    label = where or "local"
    if shared:
        return [
            f"Runtime placement: {label} (shared runner). {PLACEMENT_RUNNER_NOTE}"
        ]
    return [f"Runtime placement: {label}"]


def session_runtime_lines(runtime: Optional[Dict[str, Any]]) -> list:
    """Where and how this session runs, for every agent's environment section.

    ``runtime`` is what ``build_options_from_profile`` stamps as
    ``aih_session_runtime``: ``execution_mode`` (``local``/``worktree``),
    ``base_branch`` (worktree mode only) and ``placement_where``. Renders
    ``Execution mode: worktree`` + ``Base branch:`` (when known) for a worktree session
    (local is the default and says nothing) and the placement line(s) of
    :func:`_placement_lines`.

    Session-stable by construction, so the lines sit in the cached half of
    the prompt next to the ``Worker:`` line: a re-placed session or a new
    checkout rebuilds the prompt with the rest of its context. The current
    branch is NOT here; it changes under a running session and rides each
    turn instead. Never raises.
    """
    try:
        runtime = runtime if isinstance(runtime, dict) else {}
        lines = []
        if runtime.get("execution_mode") == "worktree":
            lines.append("Execution mode: worktree")
            if runtime.get("base_branch"):
                # An unknown base is left out, never guessed as main (#1964).
                lines.append(f"Base branch: {runtime['base_branch']}")
        lines.extend(_placement_lines(runtime.get("placement_where")))
        return lines
    except Exception:  # noqa: BLE001 — a prompt nicety never fails a connect
        return []


def _in_container() -> bool:
    """Whether this process runs inside a container. Never raises."""
    try:
        from app.core.platform import is_docker_mode

        return bool(is_docker_mode())
    except Exception:  # noqa: BLE001 — detection must never break the prompt
        return False


# ─── "Worker:" — which of the owner's machines this session runs on ──────────
#
# The owner runs several networked workers and drives sessions on any of them
# from any device (Continue here, Move to device, remote control). Without its
# own name in the prompt, an agent cannot tell that a refusal came from another
# worker, or that the screen the owner is looking at belongs to a different
# machine. These lines name the worker as the app shows it.
#
# Cache-stability: they hold only the worker's display name, device id, the
# container/host fact and the NAMES of the other workers (never their online
# state), so they change only when a worker is renamed, joins or leaves, or when
# the session moves to another worker. A move always rebuilds the prompt in the
# adopting worker's process, which renders its own identity.

#: Peers listed at most; a larger network says "and N more".
_MAX_PEER_NAMES = 8

#: Last successfully rendered lines, per process. A transient lookup failure
#: (database hiccup) reuses them instead of dropping the line: the prompt is
#: compared across turns, and a line that blinks out re-bills the cached prefix
#: and can force a reconnect.
_WORKER_LINES_CACHE: Dict[str, list] = {}


def _clean_name(value: Any) -> str:
    """A display name on one line, bounded — it lands in the system prompt."""
    text = " ".join(str(value or "").split())
    return text[:64]


def _worker_identity() -> Dict[str, Any]:
    """``{name, device_id, id_label, peers}`` for this worker. May raise.

    Networked: the member name the app shows (a shared rename wins, exactly as
    the runner directory reads it) and the network device id; peers are the
    other ACTIVE worker members, by name only. Not networked: the install row's
    name, else the host name, with the instance id; no peers.
    """
    from app.network import engine

    # The loaded context first (no database read); a worker that is networked
    # loads it at startup. A failed load raises, so the caller keeps its last
    # good answer instead of briefly calling a networked worker by host name.
    ctx = engine.cached_context() or engine.context()
    if ctx is not None:
        from app.db import network as store
        from app.network import membership

        device_id = ctx.device_id
        name = ""
        peers: list = []
        try:
            for member in store.list_members(include_revoked=False):
                if member.get("kind") != membership.KIND_WORKER:
                    continue
                if member.get("device_id") == device_id:
                    name = _clean_name(member.get("name"))
                else:
                    peer = _clean_name(member.get("name"))
                    if peer:
                        peers.append(peer)
        except Exception:  # noqa: BLE001 — fall back to the loaded context
            logger.debug("Worker identity: member listing failed", exc_info=True)
            peers = [
                _clean_name(m.name) for m in ctx.active_members()
                if m.kind == membership.KIND_WORKER and m.device_id != device_id
                and _clean_name(m.name)
            ]
        if not name:
            own = ctx.member(device_id)
            name = _clean_name(own.name if own else "")
        if not name:
            from app.core.cluster import default_device_name

            name = _clean_name(default_device_name())
        peers = sorted(set(peers), key=lambda p: (p.lower(), p))
        return {"name": name, "device_id": device_id, "id_label": "device", "peers": peers}

    instance_id = settings.effective_instance_id
    name = ""
    try:
        row = database.get_install(instance_id)
        name = _clean_name((row or {}).get("device_name"))
    except Exception:  # noqa: BLE001 — the install row is optional
        logger.debug("Worker identity: install row unavailable", exc_info=True)
    if not name:
        from app.core.cluster import default_device_name

        name = _clean_name(default_device_name())
    return {"name": name, "device_id": instance_id, "id_label": "instance", "peers": []}


def _render_worker_lines(identity: Dict[str, Any]) -> list:
    name = identity.get("name") or ""
    if not name:
        return []
    details = []
    if identity.get("device_id"):
        details.append(f"{identity.get('id_label') or 'device'} {identity['device_id']}")
    details.append("in a container" if _in_container() else "on the host")
    lines = [(
        f"Worker: {name} ({', '.join(details)}). Your shell, files and tools "
        "run on this worker."
    )]
    peers = [p for p in identity.get("peers") or [] if p and p != name]
    if peers:
        shown = peers[:_MAX_PEER_NAMES]
        more = len(peers) - len(shown)
        listed = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
        lines.append(
            f"Other workers in the owner's network: {listed}. The owner may be "
            "viewing or remote-controlling this session from another device; "
            f"messages or refusals that name another worker did not come from {name}."
        )
    return lines


def worker_identity_lines() -> list:
    """The ``Worker:`` line (plus the other-workers note), or none. Never raises.

    Fluid's ``# Environment`` section carries these lines in its
    session-stable half (the harness adapter passes them in). A failed
    lookup reuses this process's last good answer; with none, it renders
    nothing rather than failing the prompt.
    """
    try:
        lines = _render_worker_lines(_worker_identity())
    except Exception:  # noqa: BLE001 — identity is a prompt nicety, never a gate
        logger.debug("Worker identity lookup failed", exc_info=True)
        return list(_WORKER_LINES_CACHE.get("lines") or [])
    if lines:
        _WORKER_LINES_CACHE["lines"] = list(lines)
    return lines


def worker_identity_text() -> Optional[str]:
    """:func:`worker_identity_lines` joined, or None when there are none."""
    lines = worker_identity_lines()
    return "\n".join(lines) if lines else None


TURN_ENV_HEADER = "Current environment"


def checkout_branch(working_dir: Optional[str]) -> Optional[str]:
    """The branch checked out in ``working_dir``, or None (no repo, detached
    HEAD, git missing or slow). Bounded subprocess; never raises."""
    if not working_dir:
        return None
    try:
        result = subprocess.run(
            ["git", "symbolic-ref", "--short", "-q", "HEAD"],
            cwd=working_dir, capture_output=True, text=True, timeout=5,
            env=scrub_child_env(),
        )
    except Exception:
        return None
    branch = result.stdout.strip() if result.returncode == 0 else ""
    return branch or None


def generate_turn_environment_note(*, branch: Optional[str] = None, time_context: Optional[dict] = None,
                                   include_rule: bool = False) -> str:
    """Today's date and the branch, rendered fresh for one turn.

    This rides the turn's user message instead of the system prompt: it sits
    after every cache breakpoint (system tail, tool-defs tail, last stable
    history position), so a date rollover or a branch switch costs the tokens
    of these few lines rather than a re-send of the entire prefix. The model
    reads the same facts either way — only their position in the request moved.

    Re-rendered per turn rather than once per session, so the newest copy is
    always current; the header says so, because older turns keep their own
    copies in history and those can name a branch that has since changed.

    ``branch`` is the checkout's live branch (:func:`checkout_branch`); a
    worktree's base branch is session-stable and sits in the prompt instead
    (:func:`session_runtime_lines`).
    """
    from fluid.context.time_awareness import RELATIVE_TIME_RULE, turn_time_lines

    lines = turn_time_lines(**(time_context or {}))
    if include_rule:
        lines.append(RELATIVE_TIME_RULE)
    if branch:
        lines.append(f"Current branch: {branch}")
    body = "\n".join(lines)
    return (
        "<system-reminder>\n"
        f"{TURN_ENV_HEADER} (earlier copies may be stale):\n"
        f"{body}\n"
        "</system-reminder>"
    )


# ─── "# Workspace facts" — the first-turn bootstrap card ─────────────────────
#
# Without it, agents rediscover the same environment facts by probing in session
# after session: node_modules missing in a fresh worktree, which interpreter
# has pytest, that the agent browser lives on another host, that the app's own
# UI rejects proxied requests, that frontend/vite.config.ts does not exist.
# This card states the ones that are TRUE for this worker when the session
# starts. The native harness renders it on the session's first connect and
# persists the text on the session row; reconnects reuse those bytes instead
# of probing again (it sits in the cached prompt prefix, and the session's own
# setup work must not move it — see HarnessAdapter._build_workspace_card).

WORKSPACE_FACTS_HEADER = "# Workspace facts"
#: Hard ceiling on the card, in characters (~600 tokens).
WORKSPACE_FACTS_MAX_CHARS = 2400

# Keep-rank of each fact: when the card is over its ceiling, whole facts are
# left out from the highest rank down (later lines first within a rank) and
# a final line names what was left out. No fact is ever cut mid-line, so a
# link or token is either present whole or absent. The order puts first the
# facts whose absence makes the agent's first action fail or that it cannot
# rediscover cheaply, and last the ones a single `ls` or doc read recovers:
#   0 the preview-access link: minted for this session only, cannot be
#     rediscovered, and the harness records its expiry next to this card;
#   1 missing node dependencies and how to install them (a build or test
#     fails first otherwise, and the wrong fix — npm ci without a lockfile,
#     junctioned node_modules — is the usual guess);
#   2 where the agent browser runs and which address reaches this machine
#     (not discoverable from the shell);
#   3 which Python has pytest and how to invoke the backend tests;
#   4 the app's guard when this session has no preview link (saves futile
#     attempts to open the UI);
#   5 the branch-preview recipe (also in the preview-branch skill);
#   6 the pg_shim caveat (only matters once a test fails);
#   7 the Vite config file name (one `ls` away);
#   8 installed node dependencies (implied by the absence of rank 1).
_RANK_PREVIEW_LINK = 0
_RANK_NODE_MISSING = 1
_RANK_BROWSER = 2
_RANK_PYTHON = 3
_RANK_APP_NO_LINK = 4
_RANK_BRANCH_PREVIEW = 5
_RANK_PG_SHIM = 6
_RANK_VITE = 7
_RANK_NODE_INSTALLED = 8


class _Fact(str):
    """One card line (``"Label: …"``) carrying its keep-rank and the short
    label the omission note names it by. A ``str``, so callers that join or
    search the helpers' lists keep working."""

    rank: int
    label: str

    def __new__(cls, text: str, rank: int, label: Optional[str] = None) -> "_Fact":
        fact = super().__new__(cls, text)
        fact.rank = rank
        fact.label = label or text.split(":", 1)[0].strip()
        return fact


def _fact_rank(fact: str) -> int:
    return getattr(fact, "rank", _RANK_NODE_INSTALLED)


def _omission_note(omitted: list) -> str:
    labels: list = []
    for fact in omitted:
        label = getattr(fact, "label", "") or fact.split(":", 1)[0].strip()
        if label not in labels:
            labels.append(label)
    return "Left out to fit the size limit (probe if needed): " + ", ".join(labels) + "."


def _fit_facts(head: str, facts: list) -> str:
    """``head`` plus as many whole facts as fit in the ceiling, original order
    kept. Leaves facts out from the highest rank down until the card fits,
    then puts back any left-out fact that still fits in the room that frees
    (best rank first), so no fact is ever dropped to keep a lower-ranked one.
    The omission note counts against the ceiling: it names the left-out
    facts, or only their count when even the names cannot fit (a ceiling far
    below the real one)."""
    limit = WORKSPACE_FACTS_MAX_CHARS

    def render(kept: set, compact: bool) -> str:
        lines = [f"- {fact}" for i, fact in enumerate(facts) if i in kept]
        omitted = [fact for i, fact in enumerate(facts) if i not in kept]
        if omitted:
            lines.append(
                f"Left out to fit the size limit: {len(omitted)} "
                f"fact{'s' if len(omitted) != 1 else ''}." if compact
                else _omission_note(omitted)
            )
        return head + "\n".join(lines)

    def fit(compact: bool) -> str:
        kept = set(range(len(facts)))
        dropped = []
        for i in sorted(kept, key=lambda i: (-_fact_rank(facts[i]), -i)):
            if len(render(kept, compact)) <= limit:
                break
            kept.discard(i)
            dropped.append(i)
        for i in reversed(dropped):
            if len(render(kept | {i}, compact)) <= limit:
                kept.add(i)
        return render(kept, compact)

    for compact in (False, True):
        card = fit(compact)
        if len(card) <= limit:
            return card
    return head.rstrip("\n")


def _package_dirs(cwd: Path) -> list:
    """Directories under ``cwd`` (root and one level of the usual names) that
    carry a package.json, as paths relative to ``cwd``."""
    found = []
    for rel in ("", "frontend", "browser-mcp", "tools", "desktop", "mobile"):
        directory = cwd / rel if rel else cwd
        if (directory / "package.json").is_file():
            found.append(rel or ".")
    return found


def _node_dependency_facts(cwd: Path) -> list:
    """Checkout-scoped receipts; never prescribe npm ci without a lockfile."""
    from app.core.checkout_manager import shares_generated_types_with_another_checkout

    missing, present, lockless, foreign = [], [], [], []
    mobile_missing = False
    for rel in _package_dirs(cwd):
        directory = cwd / rel if rel != "." else cwd
        if (directory / "node_modules" / ".bin").is_dir():
            if shares_generated_types_with_another_checkout(directory / "node_modules", cwd):
                foreign.append(rel)
            else:
                present.append(rel)
        elif (directory / "package-lock.json").is_file():
            missing.append(rel)
        elif rel == "mobile" and _is_ai_shuffle_checkout(cwd):
            mobile_missing = True
        else:
            lockless.append(rel)
    lines = []
    if missing:
        lines.append(_Fact("Node: node_modules MISSING in " + ", ".join(missing)
                           + " — run `npm ci` there first; never junction or copy "
                           "another checkout's node_modules.", _RANK_NODE_MISSING))
    if foreign:
        lines.append(_Fact("Node: node_modules in " + ", ".join(foreign) + " is linked from "
                           "another checkout; SvelteKit 3 keeps generated types there, so "
                           "sync, check and build would use and overwrite that checkout's. "
                           "Delete the link itself (never its contents), then install "
                           "this checkout's own dependencies.", _RANK_NODE_MISSING))
    if mobile_missing:
        lines.append(_Fact("Mobile: dependencies MISSING; install frontend in this SAME "
                           "checkout, then run `npm run deps` in mobile (no lockfile: "
                           "do not run npm ci in mobile).", _RANK_NODE_MISSING))
    if lockless:
        lines.append(_Fact("Node: node_modules MISSING in " + ", ".join(lockless)
                           + "; no lockfile — use the package's documented setup, "
                           "not npm ci or another checkout's dependencies.", _RANK_NODE_MISSING))
    if present:
        lines.append(_Fact("Node: node_modules installed in " + ", ".join(present) + ".",
                           _RANK_NODE_INSTALLED, "Node (installed packages)"))
    return lines


def _interpreter_has_pytest(executable: str) -> bool:
    """Whether ``executable`` can import pytest. Bounded subprocess; False on
    any failure (a missing binary, a timeout, a broken install)."""
    import subprocess

    try:
        result = subprocess.run(
            [executable, "-c", "import pytest"],
            capture_output=True, timeout=10, check=False,
            env=scrub_child_env(),
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_PYTEST_PROBE: dict = {}


def pytest_interpreter() -> Optional[str]:
    """The first interpreter that has pytest: this process's own, then the
    conventional names on PATH. Probed once per process — the answer does not
    change while the worker runs, and the card it feeds must not either."""
    if "value" in _PYTEST_PROBE:
        return _PYTEST_PROBE["value"]
    import importlib.util
    import shutil

    found: Optional[str] = None
    try:
        if importlib.util.find_spec("pytest") is not None:
            found = sys.executable
    except (ImportError, ValueError):
        found = None
    if found is None:
        names = ("python3", "python", "py") if os.name != "nt" else ("python", "py", "python3")
        for name in names:
            resolved = shutil.which(name)
            if not resolved or os.path.normcase(resolved) == os.path.normcase(sys.executable):
                continue
            if _interpreter_has_pytest(resolved):
                found = resolved
                break
    _PYTEST_PROBE["value"] = found
    return found


#: Kill switch: ``0`` (or false/off/no) runs ``pytest --version`` for every
#: card again instead of once per process per working console script, and
#: drops the turn-start prewarm.
PYTEST_PROBE_ONCE_ENV = "AI_SHUFFLE_PERF_PYTEST_PROBE_ONCE"
# Held while probing, so a card waits for a prewarm in flight instead of
# spawning the same probe a second time.
_PYTEST_PROBE_LOCK = threading.Lock()


def _pytest_probe_once() -> bool:
    return os.environ.get(PYTEST_PROBE_ONCE_ENV, "").strip().lower() not in ("0", "false", "off", "no")


def pytest_probe_pending() -> bool:
    """Whether this process has yet to run the card's pytest probes (cheap)."""
    return _pytest_probe_once() and "value" not in _PYTEST_PROBE


def prewarm_pytest_probe() -> None:
    """Run the card's pytest probes now, off the connect path. Blocking (run
    it in a thread); never raises."""
    try:
        _pytest_probe()
    except Exception:  # noqa: BLE001 — a warm-up never fails a turn
        logger.debug("pytest probe prewarm failed", exc_info=True)


def _pytest_probe() -> Tuple[Optional[str], Optional[str]]:
    """``(interpreter with pytest, working pytest console script)``; at most
    one of them is set."""
    import shutil

    with _PYTEST_PROBE_LOCK:
        exe = pytest_interpreter()
        if exe is not None:
            return exe, None
        pytest_exe = shutil.which("pytest")
        if pytest_exe and _console_pytest_works(pytest_exe):
            return None, pytest_exe
        return None, None


def _console_pytest_works(pytest_exe: str) -> bool:
    """Whether the ``pytest`` console script at ``pytest_exe`` runs.

    Every new chat's first connect builds the card, and the spawn cost
    300-400 ms there, so a success is remembered for the process, keyed by the
    resolved path and the launcher file's identity (device, inode, mtime in ns,
    size). A cached success is used while that recorded identity is
    unchanged, and any change to it causes a new probe. Not noticed: an
    in-place overwrite that preserves all four, and a venv whose packages
    broke under an unchanged launcher. A failure is never remembered: a probe that timed out under load, or
    a script installed later, is tried again on the next card, one spawn per
    connect while it lasts, as before the cache.
    """
    import subprocess

    key = ("console", os.path.normcase(os.path.realpath(pytest_exe)))
    try:
        st = os.stat(pytest_exe)
        identity: Optional[tuple] = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        identity = None
    if _pytest_probe_once() and identity is not None and _PYTEST_PROBE.get(key) == identity:
        return True
    try:
        result = subprocess.run(
            [pytest_exe, "--version"], capture_output=True, timeout=10,
            check=False,
            env=scrub_child_env(),
        )
        works = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        works = False
    if works and identity is not None:
        _PYTEST_PROBE[key] = identity
    else:
        _PYTEST_PROBE.pop(key, None)
    return works


def _python_facts(cwd: Path, is_shuffle: bool) -> list:
    exe, pytest_exe = _pytest_probe()
    if exe is None:
        # A console script can use a different interpreter than `python` on
        # PATH. Its availability is a receipt, not permission for a global
        # install or a claim that the worker interpreter gained pytest.
        if pytest_exe:
            return [_Fact(
                f"Python: `{pytest_exe}` works (verified); run tests with it and "
                "the checkout's documented test environment, no pytest install "
                f"needed. Worker interpreter {sys.executable} has no verified pytest.",
                _RANK_PYTHON,
            )]
        return [_Fact(
            f"Python: no interpreter or executable with pytest was verified "
            f"(worker {sys.executable}); install pytest in a project venv "
            "before running the backend suite.",
            _RANK_PYTHON,
        )]
    own = os.path.normcase(exe) == os.path.normcase(sys.executable)
    if is_shuffle:
        # The path appears once, inside the command an agent copies.
        where = "this worker's own interpreter" if own else "this interpreter on PATH"
        line = (
            f"Python: {where} has pytest. Backend tests from the checkout "
            f"root: `PYTHONPATH=fluid {exe} -m pytest <test files> -q -p "
            "no:cacheprovider` (PYTHONPATH=fluid is required; no "
            "pytest-timeout, so no --timeout)."
        )
    else:
        where = "this worker's own interpreter" if own else "on PATH"
        line = f"Python: pytest is importable in `{exe}` ({where})."
    return [_Fact(line, _RANK_PYTHON)]


def _is_ai_shuffle_checkout(cwd: Path) -> bool:
    return (cwd / "app" / "preview.py").is_file() and (cwd / "fluid").is_dir()


def _shuffle_facts(cwd: Path, app_port: Optional[int], preview_url: Optional[str]) -> list:
    """Facts that are only true for an ai-shuffle checkout."""
    lines = []
    port = app_port or 8000
    ui = (
        f"This app: :{port} takes direct LAN peers only, no proxied requests, "
        "and refuses the agent browser"
    )
    if preview_url:
        # The link is the one fact no probe can recover; it is never cut.
        lines.append(_Fact(
            ui + f". To open the UI, navigate the agent browser ONCE to "
            f"{preview_url} (session-bound token). Its cookie then covers that "
            "port, also through a branch's Vite dev proxy, but cannot change "
            "auth, credentials, settings or network config.",
            _RANK_PREVIEW_LINK,
        ))
    else:
        lines.append(_Fact(
            ui + ", and this session has no preview link, so it cannot open "
            "the running UI.",
            _RANK_APP_NO_LINK,
        ))
    lines.append(_Fact(
        "Branch UI preview: build the frontend, run `python -m app.preview "
        "stamp`, then on Linux `python -m app.preview run --port 18080 "
        "--ttl-seconds 3600` under Monitor (do not daemonize; it owns the app "
        "and a disposable PostgreSQL). Remote browser: add `--host 0.0.0.0 "
        "--browser-host <worker-IP>` and open the printed access link once. "
        "Other platforms: an isolated AI_SHUFFLE_PREVIEW=1 instance "
        "(preview-branch skill). Never start a second worker on the "
        "running instance's data dir.",
        _RANK_BRANCH_PREVIEW,
    ))
    vite = "frontend/vite.config.js" if (cwd / "frontend" / "vite.config.js").is_file() else None
    if vite and not (cwd / "frontend" / "vite.config.ts").is_file():
        lines.append(_Fact(
            f"Frontend: the Vite config is `{vite}` (no vite.config.ts).",
            _RANK_VITE,
        ))
    if (cwd / "tests" / "pg_shim.py").is_file():
        lines.append(_Fact(
            "Tests: tests/pg_shim.py cannot run `SET`; failures naming SET "
            "syntax are pre-existing shim limits, not your change.",
            _RANK_PG_SHIM,
        ))
    return lines


def workspace_facts_card(
    working_dir: str,
    *,
    browser_host: Optional[str] = None,
    app_port: Optional[int] = None,
    preview_url: Optional[str] = None,
    browser_local: bool = False,
) -> str:
    """The first-turn bootstrap card. Deterministic for given filesystem
    state: every probe here is either filesystem state at render time or a
    per-process cached answer. Filesystem state changes as the session works
    (``npm ci`` fills node_modules), so callers render this once per session
    and reuse the text rather than calling it again. Never raises."""
    cwd = Path(working_dir or ".")
    lines: list = []
    try:
        is_shuffle = _is_ai_shuffle_checkout(cwd)
        lines.extend(_node_dependency_facts(cwd))
        lines.extend(_python_facts(cwd, is_shuffle))
        if browser_local:
            # The worker answers on loopback only (the desktop app), and its
            # agent browser runs on this same machine: loopback is the address
            # that works, and the preview link names it (#1789).
            browser = (
                "Agent browser: runs on this machine, and this worker listens on "
                "loopback only. Open servers you start at "
                "http://127.0.0.1:<port>."
            )
        elif browser_host:
            browser = (
                "Agent browser: may run on a different host. Bind servers you "
                f"start to 0.0.0.0 and open them at http://{browser_host}:<port>, "
                "not localhost."
            )
        else:
            browser = (
                "Agent browser: may run on a different host. Bind servers you "
                "start to 0.0.0.0 and open them by this machine's LAN address, "
                "not localhost."
            )
        lines.append(_Fact(browser, _RANK_BROWSER))
        if is_shuffle:
            lines.extend(_shuffle_facts(cwd, app_port, preview_url))
    except Exception:  # noqa: BLE001 — a card never fails a session
        logger.warning("workspace facts card failed", exc_info=True)
    head = (
        f"{WORKSPACE_FACTS_HEADER}\n"
        "Probed at session start; later turn receipts and verified setup "
        "results supersede it. Do not re-probe unchanged facts.\n"
    )
    try:
        return _fit_facts(head, lines)
    except Exception:  # noqa: BLE001 — a card never fails a session
        logger.warning("workspace facts card fitting failed", exc_info=True)
        return head.rstrip("\n")
