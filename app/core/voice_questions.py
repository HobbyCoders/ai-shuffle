"""Route ordinary AskUser calls before either the engine or the app posts a card.

A spoken question is the chat's normal public reply. It survives hang-up in
chat and its answer is a new message, not an interaction or a permission.
"""

CHAT_RULE = (
    "If you need a decision on this call, ask once in your final reply instead of using "
    "AskUser or AskUserQuestion. Then stop. Wait for the caller's answer, follow "
    "their latest correction and don't ask again. Keep approvals, permissions, "
    "Vault and sensitive input on their required paths. Never ask for secrets."
)
NOT_POSTED = "Question not posted. No answer was given. " + CHAT_RULE


def on_call(session_id: str | None) -> bool:
    """Check at tool use, not when the pooled adapter was created."""
    if not session_id:
        return False
    from app.core import voice_bridge, voice_stream
    from app.core.session_runtime import get_live_runtime

    stream = voice_stream.calls.get(session_id)
    if stream and stream.connected and not stream.closed and stream.progress is not None:
        return True
    bridge = voice_bridge.registry.get(session_id)
    if bridge and bridge.connected and bridge.active and bridge._conversation_surface:
        return True
    # A call on a mirror has no local socket. Only the runtime handling
    # its forwarded speech gets conversational replies, never later turns.
    runtime = get_live_runtime(session_id)
    return bool(getattr(runtime, "forwarded_voice", False))


def redirect(questions: list[dict]) -> str | None:
    """On a call, return guidance instead of posting unless the form needs a screen."""
    from app.core.voice_approval import needs_screen

    if needs_screen({"tool_input": questions}) or any(
        item.get("sensitive") or item.get("screen_only") for item in questions
    ):
        return None
    return NOT_POSTED
