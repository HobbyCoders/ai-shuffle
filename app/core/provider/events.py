"""
Provider-agnostic streaming message vocabulary.

These dataclasses mirror the ``claude_agent_sdk.types`` message/block classes
1:1 — same class names, same attribute names, same subclass relationships
(Task*/Hook messages extend SystemMessage so subclass-before-base isinstance
chains keep working). The streaming loops in query_engine.py /
query_background.py dispatch on THESE types; HarnessAdapter's ``_translate``
produces them from the fluid Event stream. No claude_agent_sdk import appears
in this module: it must stay importable on any backend.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union

from app.core.provider.types import ProviderEvent


# ─── Content blocks ──────────────────────────────────────────────────────────

@dataclass
class TextBlock:
    """Text content block."""
    text: str


@dataclass
class ThinkingBlock:
    """Thinking content block."""
    thinking: str
    signature: str = ""


@dataclass
class ToolUseBlock:
    """Tool use content block."""
    id: str
    name: str
    input: Dict[str, Any]


@dataclass
class ToolResultBlock:
    """Tool result content block."""
    tool_use_id: str
    content: Union[str, List[Dict[str, Any]], None] = None
    is_error: Optional[bool] = None


@dataclass
class ServerToolUseBlock:
    """Server-side tool use block (e.g. advisor, web_search, web_fetch)."""
    id: str
    name: str
    input: Dict[str, Any]


@dataclass
class ServerToolResultBlock:
    """Result block returned for a server-side tool call."""
    tool_use_id: str
    content: Dict[str, Any]


ContentBlock = Union[
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    ToolResultBlock,
    ServerToolUseBlock,
    ServerToolResultBlock,
]


# ─── Messages ────────────────────────────────────────────────────────────────

@dataclass
class UserMessage(ProviderEvent):
    """User-lane message (tool results, injected user content)."""
    content: Union[str, List[Any]]
    uuid: Optional[str] = None
    parent_tool_use_id: Optional[str] = None
    tool_use_result: Optional[Dict[str, Any]] = None


@dataclass
class AssistantMessage(ProviderEvent):
    """Assistant message with content blocks."""
    content: List[Any]
    model: str
    parent_tool_use_id: Optional[str] = None
    error: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    message_id: Optional[str] = None
    stop_reason: Optional[str] = None
    session_id: Optional[str] = None
    uuid: Optional[str] = None


@dataclass
class SystemMessage(ProviderEvent):
    """System message with metadata."""
    subtype: str
    data: Dict[str, Any]


@dataclass
class HookEventMessage(SystemMessage):
    """Hook lifecycle event (include_hook_events). Subclass of SystemMessage."""
    hook_event_name: str = ""
    session_id: Optional[str] = None
    uuid: Optional[str] = None


@dataclass
class TaskStartedMessage(SystemMessage):
    """Subagent task started. Subclass of SystemMessage."""
    task_id: str = ""
    description: str = ""
    uuid: str = ""
    session_id: str = ""
    tool_use_id: Optional[str] = None
    task_type: Optional[str] = None


@dataclass
class TaskProgressMessage(SystemMessage):
    """Subagent task progress. Subclass of SystemMessage."""
    task_id: str = ""
    description: str = ""
    usage: Any = None
    uuid: str = ""
    session_id: str = ""
    tool_use_id: Optional[str] = None
    last_tool_name: Optional[str] = None


@dataclass
class TaskNotificationMessage(SystemMessage):
    """Subagent task terminal notification. Subclass of SystemMessage."""
    task_id: str = ""
    status: str = ""
    output_file: str = ""
    summary: str = ""
    uuid: str = ""
    session_id: str = ""
    tool_use_id: Optional[str] = None
    usage: Any = None


@dataclass
class TaskUpdatedMessage(SystemMessage):
    """Background task state patch. Subclass of SystemMessage."""
    task_id: str = ""
    patch: Dict[str, Any] = field(default_factory=dict)
    status: Optional[str] = None
    session_id: Optional[str] = None
    uuid: Optional[str] = None


@dataclass
class ResultMessage(ProviderEvent):
    """Turn-terminal result with cost and usage information."""
    subtype: str
    duration_ms: int = 0
    duration_api_ms: int = 0
    is_error: bool = False
    num_turns: int = 0
    session_id: str = ""
    stop_reason: Optional[str] = None
    total_cost_usd: Optional[float] = None
    usage: Optional[Dict[str, Any]] = None
    result: Optional[str] = None
    structured_output: Any = None
    model_usage: Optional[Dict[str, Any]] = None
    permission_denials: Optional[List[Any]] = None
    deferred_tool_use: Any = None
    errors: Optional[List[str]] = None
    api_error_status: Optional[int] = None
    uuid: Optional[str] = None
    terminal_reason: Optional[str] = None
    #: The provider refused with a Retry-After longer than the client waits, so
    #: the request was surfaced, not retried: the seconds it asked for, and the
    #: epoch time that wait ends, counted from when the refusal arrived. Nothing
    #: may send again (or resume) before ``retry_at``. ``None`` otherwise.
    retry_after_seconds: Optional[float] = None
    retry_at: Optional[float] = None
    #: For a 429: whether it is a spent usage or subscription allowance (the
    #: provider transport's classification, or a rate-limit window the turn
    #: saw rejected) rather than a transient rate limit. Only a usage limit
    #: gets the usage-limit banner, a hold and a resume after its reset.
    #: ``None`` when the refusal was not a 429.
    usage_limit: Optional[bool] = None


#: The typed keys a refused turn's terminal carries (see ``ResultMessage``),
#: copied unchanged into the pump metadata, the error frame and the durable
#: terminal event. Consumers read these, never the error text.
RETRY_FIELDS = ("retry_after_seconds", "retry_at")
#: The typed usage-limit classification that rides with them.
USAGE_LIMIT_FIELD = "usage_limit"


def retry_fields(source: Any) -> Dict[str, Any]:
    """The typed refusal fields ``source`` carries (an object or a dict): each
    of :data:`RETRY_FIELDS` that is a positive number, and
    :data:`USAGE_LIMIT_FIELD` when it is a bool. Empty when it has none."""
    out: Dict[str, Any] = {}
    for key in RETRY_FIELDS:
        value = source.get(key) if isinstance(source, dict) else getattr(source, key, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            out[key] = float(value)
    flag = (source.get(USAGE_LIMIT_FIELD) if isinstance(source, dict)
            else getattr(source, USAGE_LIMIT_FIELD, None))
    if isinstance(flag, bool):
        out[USAGE_LIMIT_FIELD] = flag
    return out


@dataclass
class SteerDeliveredEvent(ProviderEvent):
    """Queued user text was handed to the running turn and the model will read it.

    Mirrors fluid's ``SteerDelivered``: ``steers`` holds one
    ``{"id": <correlation handle or None>, "text": <the user's words>}`` record
    per delivered message, in submission order, and arrives immediately after
    the frame that carried them. The id is what lets the host retire the
    durable queue row it steered from — a steer that never shows up here never
    reached the model and must still run as an ordinary turn.

    ``ends_reply`` says the messages came after a reply that was cut for them
    ("Send now"), so the model writes a new one instead of going on with it.
    """
    steers: List[Dict[str, Any]] = field(default_factory=list)
    ends_reply: bool = False
    session_id: str = ""
    uuid: Optional[str] = None


@dataclass
class StreamEvent(ProviderEvent):
    """Partial-message stream event; ``event`` is the raw API stream event."""
    uuid: str
    session_id: str
    event: Dict[str, Any]
    parent_tool_use_id: Optional[str] = None


@dataclass
class RateLimitInfo:
    """Rate limit reading (mirrors the CLI's rate_limit payload)."""
    status: str
    resets_at: Optional[int] = None
    rate_limit_type: Optional[str] = None
    utilization: Optional[float] = None
    overage_status: Optional[str] = None
    overage_resets_at: Optional[int] = None
    overage_disabled_reason: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RateLimitEvent(ProviderEvent):
    """Emitted when the provider's rate limit status changes."""
    rate_limit_info: RateLimitInfo
    uuid: str = ""
    session_id: str = ""
