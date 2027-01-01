"""Server-owned audio transports for GPT Live and fal.ai PersonaPlex.

The browser sends PCM16/24kHz mono, never provider credentials or tool events.
Delegation is dispatched by the server using the session's selected model.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from collections import deque
from itertools import groupby

from fastapi import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from app.db import database
from app.db.async_database import run_sync
# LIVE_URL is the real GPT Live socket; live_url() is it or a dev instance's fake.
from app.core.voice_endpoints import LIVE_URL, live_url  # noqa: F401
from app.core.voice_models import LIVE_MODEL, LIVE_MODELS
from app.core.voice_options import effective_options, validate_options
from app.core.voice_prompts import (
    LIVE_CONTEXT_OPENER, LIVE_INSTRUCTIONS, DELEGATION_INSTRUCTIONS, PERSONAPLEX_INSTRUCTIONS, TYPED_MESSAGE_PREFIX,
    VOICE_INSTRUCTIONS, attachment_note,
)
from app.core.voice_progress import EPHEMERAL, MAX_NOTE_BYTES, STATUS_NOTE, STEERED, STEERED_NOTE, split_bytes

logger = logging.getLogger(__name__)
MAX_FRAME_BYTES = 48_000
MAX_TEXT_BYTES = 16_000
# One typed send's attachments, and the room they may take in its frame. The
# count is the limit a forwarded send's uploads have (``control``).
MAX_TEXT_UPLOADS = 50
MAX_TEXT_UPLOAD_BYTES = 128_000
MAX_CONNECTIONS = 4
calls: dict[str, VoiceStream] = {}
_workers: set[asyncio.Task] = set()
# A handoff waits until the caller's transcript has been quiet this long, so
# words still in flight (or a continued sentence) join the same request.
SETTLE_QUIET_S = 0.7
SETTLE_MAX_S = 3.0
# A handoff can arrive before any transcript of the words it is for. It waits
# this long for them, so a short "Stop." is not taken as nothing said.
LATE_WORDS_WAIT_S = 2.0
# Caller words this close together are one utterance even when the voice was
# heard between them: it may still be talking when the caller cuts in.
ONE_UTTERANCE_GAP_MS = 700
# Caller speech with no reply yet is held this long before a checkpoint stores
# it, so a pause to think does not split one request into two chat messages.
HOLD_UNANSWERED_S = 10.0
# A reply whose transcript stopped mid-sentence is held this long before a
# checkpoint stores it. The output transcript can stall for seconds inside one
# spoken reply (#1798: "I- I'll take a" ... 8 s ... "look when they come in.").
HOLD_MID_REPLY_S = 15.0
_SENTENCE_END = re.compile(r"[.!?…][\"'”’)\]]*\s*$")
# Listening sounds GPT Live can make while the caller is still talking.
_BACKCHANNEL_WORDS = frozenset({
    "mm", "mmm", "mhm", "mmhmm", "hm", "hmm", "uh", "uhhuh", "huh", "um",
    "yeah", "yep", "yup", "ok", "okay", "right", "sure", "alright", "gotcha",
    "i", "see", "got", "it", "cool",
})


# Non-lexical sounds a transcript can contain when only noise or breath was heard.
_NOISE_WORDS = frozenset({"uh", "um", "umm", "hm", "hmm", "mm", "mmm", "mhm", "ah", "oh", "er", "erm", "huh"})
_TRAILING_NOISE = re.compile(rf"(?:\b(?:{'|'.join(sorted(_NOISE_WORDS))})\b\W*)+$", re.IGNORECASE)


NO_REQUEST_NOTE = ("No words were heard for that handoff, so nothing was handed off. "
                   "Do not report work. If the user did ask for something, ask them to repeat it.")
APPROVAL_ANSWER_NOTE = ("The caller's words were taken as their answer to the waiting approval question, "
                        "so nothing was handed off. The app will report the decision. If they "
                        "asked for something else, ask them to repeat it once the approval is settled.")
# A spoken approval answer is heard once the caller has been quiet this long
# (or as soon as the voice starts replying, which means GPT Live heard the end
# of their turn). Longer than SETTLE_QUIET_S: "yes… but wait" must not approve.
APPROVAL_SETTLE_S = 1.5
# A natural pause for a held spoken note: nobody has spoken for this long, and
# longer when the caller spoke last and the voice has not answered yet.
PAUSE_QUIET_S = 1.5
PAUSE_AFTER_CALLER_S = 3.0
# One status question gets one answer: on Grok the app's shortcut (a handoff
# whose words are a status question) and the voice's own check_work tool each
# skip a caller turn (``caller_turn``) the other already answered. A new
# question is a new turn and is always answered, however soon it follows.
STATUS_TOLD_NOTE = "You just told the caller the current work status; do not repeat it."
# A handoff for caller words the app already handed off (Grok: check_work at
# idle was taken as the request): closed quietly, never a second chat turn.
ALREADY_HANDED_OFF_NOTE = ("These words were already handed off as a request and are being worked on; "
                           "its reply arrives later as its own note. Say nothing new about it now.")
ALREADY_STOPPED_NOTE = ("The caller's stop was already carried out and answered. Nothing was handed off. "
                        "Say nothing new about it now.")
MERGED_REQUEST_NOTE = ("This handoff was combined with the request already handed off "
                       "while the user was still speaking; its result will follow.")
# Call health (#1824). The browser is told how long ago the last microphone
# frame arrived every HEALTH_PUSH_S; one INFO line per HEALTH_LOG_S records the
# call's audio figures so a report can be diagnosed from the log alone.
HEALTH_PUSH_S = 2.0
# A call ends once its browser has sent nothing for this long. The server runs
# without WebSocket pings, so a phone that loses its network or a killed app
# can leave the socket looking open for many minutes, and a call with no length
# limit would keep its provider session (and its renewals) going. While the
# call is up the browser sends microphone audio every 20 ms, and client_stats
# every 5 s even when muted (a hidden tab may slow timers to about once a
# minute). A browser that loses its connection gives up and reopens the socket
# with resume=1 within about 30 s, so two minutes of silence means it is gone.
BROWSER_SILENT_END_S = 120.0
# The audio socket's close for that end (#741). A plain 1000 read as an
# intentional server hangup, so a phone whose page was suspended never tried to
# come back. This code tells the browser it may reopen the call with resume=1;
# the frontend mirrors it (voiceAudioStream.ts CLIENT_INACTIVE_CLOSE_CODE).
BROWSER_SILENT_CLOSE_CODE = 4100
BROWSER_SILENT_CLOSE_REASON = "client-inactive"
# A gap this long between two browser frames is logged with the page state the
# browser reports (visibility, freeze/resume, online), so a suspended page can
# be told apart from a network outage.
BROWSER_GAP_LOG_S = 15.0
HEALTH_LOG_S = 30.0
# No microphone frame for this long while the browser says it is unmuted is
# logged as a warning (the browser shows its own state after a few seconds).
MIC_SILENT_WARN_S = 10.0
# GPT Live that heard the caller earlier in this provider session but has not
# transcribed this much speech-level microphone audio since is treated as deaf
# and its session is replaced, at most once per PROVIDER_DEAF_COOLDOWN_S.
PROVIDER_DEAF_VOICED_S = 20.0
PROVIDER_DEAF_COOLDOWN_S = 300.0
# Speech-level microphone audio only counts toward deafness while the voice
# itself has been quiet this long (its own speech may leak into the mic).
PROVIDER_DEAF_OUTPUT_QUIET_S = 1.0
# Provider PCM16 whose peak stays below this is near-silence, not speech: the
# quiet a WebRTC track keeps sending between replies, after Opus decoding
# (codec noise and the decay of the last word). About -50 dBFS. The browser's
# playback worklet uses the same level (voicePlayback.worklet.js, AUDIBLE).
AUDIBLE_PEAK = 100
_CLIENT_STAT_KEY = re.compile(r"[a-z0-9_]{1,32}")
_CLIENT_STAT_TEXT = re.compile(r"[a-z0-9-]{0,24}")
MAX_CLIENT_STATS = 32


def sanitize_client_stats(stats) -> dict:
    """Keep the browser's numeric call figures; nothing else reaches the log."""
    import math
    clean: dict = {}
    if not isinstance(stats, dict):
        return clean
    for key, value in list(stats.items())[:MAX_CLIENT_STATS]:
        if not isinstance(key, str) or not _CLIENT_STAT_KEY.fullmatch(key):
            continue
        if isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, (int, float)) and math.isfinite(value):
            clean[key] = round(value, 1) if isinstance(value, float) else value
        elif isinstance(value, str) and _CLIENT_STAT_TEXT.fullmatch(value):
            clean[key] = value
    return clean


def _age(now: float, at: float | None) -> str:
    return "never" if at is None else f"{now - at:.1f} s ago"


def audible(pcm: bytes) -> bool:
    """Whether native-order PCM16 reaches :data:`AUDIBLE_PEAK` anywhere."""
    samples = memoryview(pcm)[:len(pcm) // 2 * 2].cast("h")
    return bool(samples) and (max(samples) >= AUDIBLE_PEAK or min(samples) <= -AUDIBLE_PEAK)


def is_backchannel(text: str) -> bool:
    """True for an acknowledgment-only utterance such as "Mm-hmm." or "Yeah."."""
    words = re.findall(r"[a-z]+", text.lower().replace("-", ""))
    return 0 < len(words) <= 4 and all(word in _BACKCHANNEL_WORDS for word in words)


def is_noise(text: str) -> bool:
    """True when a caller transcript holds no words, only sounds like "Hmm." or "uh"."""
    return all(word in _NOISE_WORDS for word in re.findall(r"\w+", text.lower()))


def control_aside(words: str) -> bool:
    """Recognizable no-work speech only. An unclaimed command is not consent to continue."""
    from app.core.voice_status import is_status_question

    return is_noise(words) or is_backchannel(words) or is_status_question(words)


def only_control_asides(entries) -> bool:
    """A confirmation must not hide an earlier instruction in the same handoff."""
    return all(control_aside("".join(e["text"] for e in group))
               for role, group in groupby(entries, key=lambda e: e["role"]) if role == "user")


def _same_clock(a: dict, b: dict) -> bool:
    """Both carry a start time, on the timeline of the same provider session."""
    return None not in (a.get("start_ms"), b.get("start_ms")) and a.get("session") == b.get("session")


def _spoken_order(entries) -> list[dict]:
    """Caption deltas in the order they were spoken: GPT Live can transcribe
    the caller after the reply. Those without times keep their arrival order."""
    ordered: list[dict] = []
    for e in entries:
        at = len(ordered)
        while at and _same_clock(e, ordered[at - 1]) and (
                (e["start_ms"], e["role"] != "user") < (ordered[at - 1]["start_ms"], ordered[at - 1]["role"] != "user")):
            at -= 1
        ordered.insert(at, e)
    return ordered


def _finished(text: str) -> bool:
    """``text`` holds words and ends a sentence. An "um" finishes nothing."""
    words = _TRAILING_NOISE.sub("", text)
    return not is_noise(words) and _SENTENCE_END.search(words) is not None


def _same_thought(said: list[dict], reply: list[dict], after: dict) -> bool:
    """The caller carries on with ``said`` in ``after``, across a voice ``reply``.

    They do when hardly any time passed since their last sound: the voice was
    talking over them. A listening sound ("Mm-hmm.") also leaves an unfinished
    sentence open for as long as the caller pauses. An "um" on its own is not a
    thought to carry on with.
    """
    words = "".join(e["text"] for e in said)
    if is_noise(words):
        return False
    last = said[-1]
    if _same_clock(last, after):
        gap = after["start_ms"] - max(last["start_ms"], last.get("offset_ms") or 0)
        if gap < ONE_UTTERANCE_GAP_MS:
            return True
    else:
        gap = (after["at"] - last["at"]) * 1000 if "at" in last and "at" in after else ONE_UTTERANCE_GAP_MS
    # A sound caption() dropped was whole when it was judged; here it may be in pieces.
    listening = all(e.get("listening") for e in reply) or is_backchannel("".join(e["text"] for e in reply))
    return listening and (gap < ONE_UTTERANCE_GAP_MS or not _finished(words))


def _caller_thoughts(entries) -> list[str]:
    """What the caller said in ``entries``, in spoken order, split where the
    voice answered. Caption deltas can split a word: they are joined as they came."""
    thoughts, said, reply = [], [], []
    for by_caller, group in groupby(_spoken_order(entries), key=lambda e: e["role"] == "user"):
        turn = list(group)
        if not by_caller:
            reply = turn
            continue
        if said and any(re.search(r"\w", e["text"]) for e in reply) and not _same_thought(said, reply, turn[0]):
            thoughts.append(said)
            said = []
        said = said + turn
    return ["".join(e["text"] for e in thought) for thought in (*thoughts, said)]


def newest_utterance(entries) -> str:
    """The caller's newest utterance in ``entries``: their words back to the
    voice's last spoken words.

    The one place a caller turn is read as a status question, for the handoff
    shortcut and Grok's check_work alike: turns the voice already answered
    (small talk, an earlier status question) are not part of the question.
    Voice words after the caller's (spoken with the tool call) do not end it.
    Read in spoken order, and a voice talking over the caller does not split
    what they say: "Do not", reply, "stop." is never taken for "stop.".
    Only an "um" since the voice spoke leaves the words before it newest."""
    return next((words.strip() for words in reversed(_caller_thoughts(entries)) if not is_noise(words)), "")


def live_session_config(config: dict, history: list[dict]) -> dict:
    from app.core.query_options import decode_provider_model
    model = config.get("model") if config.get("model") in LIVE_MODELS else LIVE_MODEL
    o = validate_options(model, config.get("options") or {})
    delegation = {"type": "client"}
    if o["delegation_type"] == "responses" and not config.get("conversation_surface"):
        decoded = decode_provider_model(o["delegation_model"])
        if not decoded:
            raise ValueError("Responses delegation needs a provider-bound model")
        backend = {
            "model": decoded[1],
            "instructions": o["delegation_instructions"] or DELEGATION_INSTRUCTIONS,
            # No app tools are exposed to provider-managed delegation.
            "tools": [],
        }
        if o["delegation_effort"]:
            backend["reasoning"] = {"effort": o["delegation_effort"]}
        delegation = {"type": "responses", "responses": backend}
    return {
        "model": model,
        "instructions": o["instructions"] or LIVE_INSTRUCTIONS,
        "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": config["voice"]}},
        "delegation": delegation,
        "input": history,
    }


def live_opening_event(text: str) -> dict:
    """Speak ``text`` first, word for word (the Settings voice sample)."""
    return live_greeting_event(
        "Greet immediately without waiting for the caller. Say these opening words in their written language, then pause and listen: " + text)


def live_greeting_event(content: str) -> dict:
    """An instruction append that makes GPT Live speak first.

    Its acknowledgement triggers the "begin now" commentary (receive_upstream).
    """
    import uuid
    return {
        "type": "session.instructions.append", "event_id": str(uuid.uuid4()),
        "delegation_id": None,
        "content": content,
    }


def _turn_reply(session_id: str, turn_id: str) -> str:
    """Read only this handoff's public answer, never another turn or reasoning."""
    from app.db import session_events
    from app.db.session_questions import discards_attempt
    seq = 0
    parts = []
    while True:
        batch = session_events.get_events(session_id, from_seq=seq, limit=500)
        if not batch:
            break
        for event in batch:
            seq = max(seq, event["seq"])
            if event.get("turn_id") != turn_id:
                continue
            payload = event.get("payload") or {}
            kind = event.get("event_type")
            if kind == "tool.result" or discards_attempt(kind, payload):
                parts = []
            elif kind == "assistant.text_delta":
                parts.append(payload.get("text") or "")
            elif kind == "message.assistant" and payload.get("kind") in (None, "text"):
                parts.append(payload.get("content") or "")
    return "".join(parts).strip()


def commentary_chunks(text: str, size: int | None = MAX_NOTE_BYTES):
    """Stay below Live's 500-token append cap without silently losing a result.

    Pieces break between sentences or words where possible, so a word is
    never spoken in two halves. ``size`` None keeps the text in one piece,
    for a transport that speaks each append as its own response (Grok).
    """
    if size is None:
        yield text
        return
    yield from split_bytes(text, size)


async def conversation_model(row):
    """Use the same selection at call attachment and when accepting speech."""
    selected = (row or {}).get("model")
    normal_conversation = row is not None and "mode" in row and row.get("mode") != "voice"
    if not selected and normal_conversation:
        profile = await run_sync(database.get_profile, row.get("profile_id")) or {}
        profile_config = profile.get("config") or {}
        if isinstance(profile_config, str):
            profile_config = json.loads(profile_config)
        selected = row.get("launched_model") or profile_config.get("model")
        if not selected and not row.get("provider_id"):
            # No model named: the same default build_options_from_profile uses.
            from app.core.credential_gate import default_run_selection
            # A voice delegation is not a typed owner turn: keep the
            # unattended order rather than the most used chat model. Its
            # pick is validated with the servable rule below, so no gateway.
            selected = await run_sync(
                default_run_selection, prefer_most_used=False, servable_only=True,
            )
    return selected


async def delegate_to_selected_model(session_id: str, transcript: str, on_submitted=None, *,
                                     spoken: str | None = None, command: str | None = None,
                                     caller: str | None = None, uploads: dict | None = None,
                                     lease=None, direct_provider: str | None = None,
                                     direct_text: bool = False, api_user_id: str | None = None,
                                     words: str | None = None) -> str:
    """Hand one voice request to the conversation's chat agent.

    ``spoken`` is the caller's own words when ``transcript`` is a context
    block (the streamed transports); a conversation another worker runs
    records those words as the request (``voice_remote``). ``command`` is
    the forwarded request's ``command_id`` there, so a repeat is deduped.

    ``caller`` is who started the call, as the route that opened it
    authenticated them (``session_modes.caller_of``), never a value from the
    call itself. It is stamped on the turn as a typed send's is (#654); None
    stamps it unknown, which keeps the no-project ceiling.

    ``uploads`` are the attachment fields a chat send's turn carries, so the
    turn validates them when it runs, here or on the worker it is forwarded to.

    ``api_user_id`` is the key that opened the call (None for the owner). The
    request is refused once that key has lost the conversation, and otherwise
    runs as it. ``words`` is what its caller said, when ``transcript`` is a
    voice model's wording of it: the turn keeps them (else ``spoken``, else
    ``transcript``) for the chat, in case the request never runs.

    Returns "" when the request went through (with ``on_submitted``), else
    the note the voice should hear; a non-empty answer is an error to the
    sideband's ``submit_to_chat``. A conversation another worker runs that
    answered without a turn id also returns "" without calling
    ``on_submitted``: no events of its own will follow.
    """
    from app.core import api_user_scope, turn_manager, voice_remote
    from app.core.provider_agent import validate_provider_model
    from app.core.query_options import decode_provider_model
    from app.db import turns

    # The transport checked the speech stamp before entering here. Pin it
    # across every await, including admission into the ordinary chat queue.
    revision = lease.revision if lease is not None else None
    row = await run_sync(database.get_session, session_id)
    owner = voice_remote.owner_of(row)
    if lease is not None and (owner or uploads is not None or not row or row.get("mode") == "voice"):
        raise ValueError("Computer control requires local conversation speech.")
    refusal = await run_sync(api_user_scope.attached_refusal, api_user_id, row) if api_user_id else None
    if refusal:
        return f"Nothing was sent to chat: {refusal}"
    if owner:
        return await _delegate_to_owner(owner, row, transcript, on_submitted, spoken, command, caller, uploads,
                                        **({"api_user_id": api_user_id} if api_user_id else {}))
    selected = await conversation_model(row)
    normal_conversation = row is not None and "mode" in row and row.get("mode") != "voice"
    if not selected:
        return "No chat model is selected. Ask the user to choose one in the composer."
    decoded = decode_provider_model(selected)
    provider_id, model_id = decoded if decoded else (None, selected)
    if provider_id:
        # The same rule as a typed send to this chat (query_options): a main
        # session runs any enabled provider, custom gateways included. The
        # stricter servable rule is for cross-provider workers; it refused every
        # call on a custom-provider chat with "model unavailable".
        validation = await run_sync(validate_provider_model, provider_id, model_id, require_servable=False)
        if not validation.ok:
            return "The selected chat model is unavailable. Ask the user to choose another model."
    if direct_provider:
        from app.core.astra_control import binding as direct_binding
        if not lease or (await direct_binding(row) or {}).get("provider_id") != direct_provider:
            raise ValueError("The computer call model changed.")
    binding = row.get("voice_config") or {}
    if isinstance(binding, str):
        binding = json.loads(binding)
    # Direct speech is the user input, not a voice assistant's delegation.
    instructions = "" if direct_provider else DELEGATION_INSTRUCTIONS
    from app.core.voice_models import CODEX_MODELS, GROK_MODEL, SUPERGROK_MODEL
    if binding.get("model") in (*LIVE_MODELS, GROK_MODEL, SUPERGROK_MODEL, *CODEX_MODELS):
        options = validate_options(binding["model"], binding.get("options") or {})
        instructions = options["delegation_instructions"] or DELEGATION_INSTRUCTIONS
    if direct_provider:
        # The desktop rules live on this turn's native surface. Don't replay
        # them with each queued utterance, especially after the call ends.
        instructions = "Follow the latest input on this call. If it is missing, wait for the caller."
    elif lease is not None:
        instructions += "\n\n" + lease.instructions
    # Submit to the SAME session: reuse its history/client and normal queue,
    # approval, stop, placement and model-switch semantics. No worker creation.
    overrides = {key: row.get(key) for key in ("effort", "permission_mode", "context_window", "fast")}
    if direct_provider:
        overrides["effort"] = "low"
        provider_id = direct_provider
    elif provider_id is None and normal_conversation:
        provider_id = row.get("provider_id")
    # The voice guidance is NOT a system-prompt append: that changed the
    # cached prefix on every switch between typed and spoken turns. It rides
    # this turn's own message instead (session_runtime, voice_turn_note).
    overrides.update(model=selected, provider=provider_id)
    # VoiceStream flushes the spoken exchange before handing off. Keep the
    # context for the engine without adding a second giant user bubble.
    # ``voice_delegation``: this prompt was written by a voice model (the
    # Realtime ``submit_to_chat`` request) or wraps the call transcript (Live).
    # It is never the owner's own answer to an assistant_confirm question;
    # turn_manager skips it, and spoken approvals are decided from the caller's
    # audio transcript by app.core.voice_approval instead.
    payload: dict = {"user_message_already_recorded": not direct_text, turn_manager.VOICE_DELEGATION: True,
                     VOICE_INSTRUCTIONS: instructions, **(uploads or {})}
    # In a key's chat the delegated turn runs as the key (a key may open the
    # audio socket on its own session).
    payload.update(await run_sync(api_user_scope.call_stamp, api_user_id, row))
    if api_user_id:
        payload[turns.VOICE_WORDS_KEY] = words or spoken or transcript
    if lease is not None:
        lease.require_current(revision)
    turn_id = await turn_manager.submit_async(
        session_id, "user", prompt=transcript, profile_id=row["profile_id"],
        project_id=row.get("project_id"), worktree_id=row.get("worktree_id"),
        overrides=overrides,
        payload=payload,
        caller=caller,
    )
    if lease is not None:
        lease.submitted(turn_id, revision)
    # submit_async only kicks the scheduler, which never runs a row while a
    # turn is live. Hand the row to that running turn at its next tool
    # boundary, as a typed message is (#1990). The queue stays the
    # correctness path: an undelivered steer runs as its own turn.
    try:
        from app.core.session_runtime import try_steer_pending
        steered = await try_steer_pending(session_id)
    except Exception:  # noqa: BLE001 — the queue is the correctness path
        logger.debug("Voice: steer attempt failed for %s", session_id, exc_info=True)
    else:
        if steered:
            logger.info("Voice: steered delegated turn %s into the running turn of %s (%d message(s))",
                        turn_id, session_id, steered)
    if on_submitted is not None:
        # The call-wide event subscriber follows progress, parking and later
        # wakes. Do not hold the handoff open or lose results after ten minutes.
        await on_submitted(turn_id)
        return ""
    if direct_provider:
        # There is no narrator waiting for a result. Keep listening for
        # corrections while the ordinary chat owns completion and display.
        return ""
    settled = await turn_manager.wait_settled(turn_id, timeout=600)
    if settled is None or settled["state"] == "parked":
        return "Work is continuing in chat. No final result is available yet."
    if settled.get("stop_reason") == STEERED:
        # Delivered into the turn already running: this row never runs, so it
        # has no reply of its own. The answer comes with that turn.
        return STEERED_NOTE
    if settled["state"] != "completed":
        return "The chat task was stopped or failed. Do not claim it succeeded. Check chat for details."
    return await run_sync(_turn_reply, session_id, turn_id) or "The chat task finished without a spoken result."


async def _delegate_to_owner(owner: str, row: dict, transcript: str, on_submitted, spoken: str | None,
                             command: str | None = None, caller: str | None = None,
                             uploads: dict | None = None, api_user_id: str | None = None) -> str:
    """:func:`delegate_to_selected_model` for a conversation another worker runs.

    The owner runs the request in the session's own model and mode, so no
    model is picked or validated here. Its reply comes back through the
    synced events (``VoiceProgress``); there is no local turn to wait on.
    ``caller`` travels as a typed send's does (``control.submit_turn``).
    """
    from app.core import voice_remote
    from app.network import control

    binding = row.get("voice_config") or {}
    if isinstance(binding, str):
        binding = json.loads(binding)
    instructions = DELEGATION_INSTRUCTIONS
    from app.core.voice_models import CODEX_MODELS, GROK_MODEL, SUPERGROK_MODEL
    if binding.get("model") in (*LIVE_MODELS, GROK_MODEL, SUPERGROK_MODEL, *CODEX_MODELS):
        options = validate_options(binding["model"], binding.get("options") or {})
        instructions = options["delegation_instructions"] or DELEGATION_INSTRUCTIONS
    try:
        turn_id = await voice_remote.submit(owner, row, transcript, instructions=instructions, spoken=spoken,
                                            command=command, caller=caller, uploads=uploads,
                                            **({"api_user_id": api_user_id} if api_user_id else {}))
    except control.MaybeApplied as exc:
        # Reached the owner with no answer: it may be queued there. Saying
        # "nothing was sent" would invite the caller to ask again (#700).
        logger.warning("Voice: a forwarded request on %s may have reached its owner: %s", row["id"], exc)
        return voice_remote.maybe_applied_note(exc)
    except (control.RunnerUnreachable, control.ControlRefused) as exc:
        logger.warning("Voice: could not forward a request on %s to its owner: %s", row["id"], exc)
        return voice_remote.unreachable_note(exc)
    logger.info("Voice: forwarded a request on %s to its owner (turn %s)", row["id"], turn_id)
    if on_submitted is None:
        return voice_remote.SENT_NOTE
    if turn_id:
        await on_submitted(turn_id)
    # An owner that answered without a turn id still took the request: it is
    # a success (the sideband's ``ok``), with nothing to follow. A streamed
    # call sees that ``on_submitted`` never ran and says SENT_NOTE (#706).
    return ""


# A dropped GPT Live connection is retried with backoff for about 20 seconds,
# long enough for a phone to move between Wi-Fi and mobile data. No attempt
# starts after RECONNECT_WINDOW_S; each attempt (connect plus session start)
# has its own limit, so the call ends at most about 30 seconds after the drop.
RECONNECT_DELAYS = (0.5, 1.0, 2.0, 4.0, 4.0, 4.0, 4.0)
RECONNECT_WINDOW_S = 20
RECONNECT_ATTEMPT_S = 10
# Upper bound on connections restored after a failure within
# RECONNECT_BUDGET_S, so a provider that keeps dropping cannot hold a call in a
# reconnect loop. Planned renewals, and a provider closing a session that had
# lived at least RENEW_MIN_AGE_S because it expired, are not failures and never
# count, so a call with no length limit can run for as long as the caller stays.
MAX_RECONNECTS = 12
RECONNECT_BUDGET_S = 3600
# Renew a Live session this long before the expires_at it reports, at a quiet
# moment if one comes, and no later than RENEW_LAST_S before expiry.
RENEW_LEAD_S = 120
RENEW_LAST_S = 15
RENEW_QUIET_S = 1.5
RENEW_MIN_AGE_S = 60
# Delegation results and progress notes sent while the connection is being
# restored wait for the new session. Microphone audio is never held.
MAX_HELD_EVENTS = 64
# Handoff ids of replaced provider sessions, and typed-message ids, kept for
# dedupe. Both are bounded so a call with no length limit cannot grow them.
MAX_STALE_DELEGATIONS = 400
MAX_TYPED_IDS = 64
PROVIDER_CLOSE_RECONNECT = frozenset({"expired", "connection_lost"})
RESUME_NOTE = ("The voice connection was renewed in the middle of this call. Continue the "
               "conversation from where it left off. Do not greet the caller again.")
DROPPED_MESSAGE = ("The voice connection dropped and could not be restored. "
                   "Your conversation is saved; start the call again to keep talking.")
CONNECT_FAILED_MESSAGE = "Could not connect to the voice provider. Try starting the call again."


class VoiceConnectionLost(Exception):
    """The provider connection dropped and every reconnect attempt failed."""


class VoiceReconnectRefused(ValueError):
    """A definite provider refusal: another reconnect attempt cannot fix it."""


_login_renewals: set[asyncio.Task] = set()


async def renew_subscription_login(refresh, provider_id, token, *, label, session_id) -> bool:
    """Finish rotating and saving a login even if the voice attempt is cancelled."""
    async def renew():
        try:
            return await refresh(provider_id, stale_access_token=token)
        except Exception:
            # Refresh exceptions can carry subscription headers; log no details.
            logger.warning("%s voice: login renewal after 401 failed for session %s", label, session_id)
            return False

    task = asyncio.create_task(renew())
    _login_renewals.add(task)  # Keep a strong reference after a cancelled waiter.
    task.add_done_callback(_login_renewals.discard)
    return await asyncio.shield(task)


def describe_close(exc: BaseException | None) -> str:
    """Name a failure for the log, with the WebSocket close codes and reasons.

    A dropped socket reads like "ConnectionClosedError: no close frame
    received or sent" (the TCP connection ended without a WebSocket close
    from either side) or "sent 1011 (internal error) keepalive ping timeout;
    no close frame received" (our keepalive gave up), which is what tells the
    causes apart afterwards.
    """
    if exc is None:
        return "no error"
    cause = exc.__cause__
    if isinstance(exc, VoiceConnectionLost) and cause is not None:
        return f"{exc} Last failure: {describe_close(cause)}"
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text[:200]}" if text else type(exc).__name__


class VoiceStream:
    # The largest piece of one work note: GPT Live caps an append at 500
    # tokens. None sends a note whole, for a transport that turns every
    # append into its own spoken response (Grok, #732).
    append_bytes: int | None = MAX_NOTE_BYTES
    # A media track that streams silence between replies (WebRTC). Only its
    # audible audio then counts as the voice talking; on every other
    # transport each provider audio chunk does, as before.
    output_carries_silence = False

    def __init__(self, websocket: WebSocket, row: dict, config: dict, api_key: str, max_minutes: int,
                 api_user_id: str | None = None, resumed: bool = False, caller: str | None = None):
        self.websocket = websocket
        self.session_id = row["id"]
        # The API key that opened the call (None for the owner): spoken
        # approvals re-check its access exactly as a tap on the card would.
        self.api_user_id = api_user_id
        # Who opened the audio socket, as it authenticated them
        # (``session_modes.caller_of``). Stamped on every request this call
        # submits, as the chat socket stamps a typed send (#654).
        self.caller = caller
        self.lease = None  # Held by this socket only; never recovered by session id.
        self._last_voiced_at = float("-inf")
        self._last_speech_ms = float("-inf")
        self._control_timer: asyncio.TimerHandle | None = None
        self._control_from_seq = 0
        self._control_wait_until = 0.0
        # The browser reopened a dropped audio socket (``resume=1``): this is
        # the same call carrying on, so it never greets again.
        self.resumed = resumed
        self.approval_lock = asyncio.Lock()
        self.approval_consumed: set[int] = set()
        self.approval_task: asyncio.Task | None = None
        self.approval_now = False
        self.config = config
        self.options = effective_options(config)
        self.api_key = api_key
        # The call-length limit; None when voice_max_call_minutes is 0 (no limit).
        self.max_seconds = max_minutes * 60 if max_minutes and max_minutes > 0 else None
        self.started_at = time.time()
        self.connected = False
        self.closed = False
        self.upstream = None
        self.first_frame = None
        self.opening_event_id: str | None = None
        # Provider connection lifecycle: GPT Live reconnects and renewals.
        self.closed_event = asyncio.Event()
        self.restoring = False
        self.reconnects = 0
        # When recent failure reconnects happened (monotonic), for MAX_RECONNECTS.
        self.failures: deque[float] = deque()
        # When the current provider session started (monotonic).
        self.session_started_at = time.monotonic()
        self.held: deque[dict] = deque()
        # Ordered (oldest first) so the oldest ids are dropped past the bound.
        self.stale_delegations: dict[str, None] = {}
        self.typed_ids: dict[str, None] = {}
        self.expires_at: float | None = None
        self.provider_close_reason: str | None = None
        self.last_drop: BaseException | None = None
        # The browser's close code, logged when the browser leg ends the call.
        self.browser_close: str | None = None
        # Set once run() has cleaned up, so a reconnecting browser can wait
        # for this call's last words to be stored (take_over).
        self.finished = asyncio.Event()
        self.transcript: deque[dict] = deque(maxlen=200)
        # Voice sounds left out of the transcript (caption), for as_heard only.
        self.listening_sounds: deque[dict] = deque(maxlen=50)
        self.pending = {"user": "", "assistant": ""}
        # Where each pending reply fragment starts: (start_ms on the session
        # timeline, offset into pending["assistant"]). False once a fragment
        # arrived without timing, so arrival order is all there is to go by.
        self.reply_starts: list[tuple[float, int]] = []
        self.reply_timed = True
        self.last_caption_at = 0.0
        self.caption_ids = {"user": 0, "assistant": 0}
        self.delegations: set[str] = set()
        self.delegation_task: asyncio.Task | None = None
        # The tasks handing requests to the chat now, oldest first (start_handoff).
        self.submitting: dict[asyncio.Task, None] = {}
        self.send_lock = asyncio.Lock()
        self.flush_lock = asyncio.Lock()
        # The pending caller text was typed into the call, not spoken.
        self.pending_typed = False
        # What that typed text carried, already validated.
        self.pending_uploads: list[str] = []
        self.last_caption_role = None
        self.last_assistant_caption_ids: tuple[str | None, str | None] = (None, None)
        self.progress = None
        # Caller turns heard so far (see caller_turns_from_captions); the turn
        # a status answer last covered; the turn the settling handoff began
        # in; and delegated_seq as a check_work conversion left it.
        self.caller_turn = 0
        self.status_told_turn = -1
        self.settling_turn = 0
        self.converted_seq: int | None = None
        self.converted_note = ALREADY_HANDED_OFF_NOTE
        self.transcript_seq = 0
        self.delegated_seq = 0
        self.last_user_caption_at = 0.0
        self.last_user_seq = 0
        # Delegation ids waiting for the caller's words to settle; None when idle.
        self.settling: list[str] | None = None
        # Call health (#1824): monotonic times, None until the first event.
        self.mic_frames = 0
        self.mic_bytes = 0
        self.mic_voiced_s = 0.0
        self.last_mic_at: float | None = None
        self.out_frames = 0
        self.out_bytes = 0
        self.last_out_at: float | None = None
        # The last provider audio that was speech, not streamed quiet: the
        # deaf-session watchdog's "the voice is talking" (#1824).
        self.last_audible_out_at: float | None = None
        self.provider_events = 0
        self.last_provider_at: float | None = None
        self.heard = 0
        self.last_heard_at: float | None = None
        # Caller speech the current provider session has heard / not heard yet.
        self.heard_this_session = False
        self.unheard_voiced_s = 0.0
        self.deaf = asyncio.Event()
        self.last_deaf_restart = float("-inf")
        self.client_stats: dict = {}
        self.mic_warned = False
        # When the browser last sent anything (monotonic), for BROWSER_SILENT_END_S.
        self.last_browser_at = time.monotonic()
        # Seconds between the latest browser frame and the one before it.
        self.browser_gap = 0.0
        # Set when the server ends the call because the browser went silent;
        # the audio socket then closes with BROWSER_SILENT_CLOSE_CODE.
        self.inactive_for: int | None = None
        # The network worker that runs this conversation when it is not this
        # one (#700): the call then writes nothing into the local mirror and
        # forwards what the caller asks for (app.core.voice_remote).
        self.remote_owner: str | None = None
        # One id per call for the forwarded requests' command ids.
        self.call_key = uuid.uuid4().hex[:12]
        # Live video input (app.core.voice_video): GPT-Live-1.2 engines only,
        # None (no video events at all) for every older engine. This plain
        # socket cannot carry video; LiveRtcVoiceStream replaces it.
        from app.core import voice_video
        from app.core.voice_models import CODEX_12_MODEL, LIVE_12_MODEL
        self.video: voice_video.VideoChannel | None = None
        if config.get("model") == LIVE_12_MODEL:
            self.video = voice_video.VideoChannel(self, unavailable=voice_video.UNAVAILABLE_RUNTIME)
        elif config.get("model") == CODEX_12_MODEL:
            self.video = voice_video.VideoChannel(self, unavailable=voice_video.UNAVAILABLE_SUBSCRIPTION)

    @property
    def is_live(self):
        return self.config["model"] in LIVE_MODELS

    @property
    def upstream_url(self):
        return live_url() if self.is_live else "wss://fal.run/fal-ai/personaplex/realtime"

    # How the provider is named in the reconnect log lines.
    provider_label = "GPT Live"
    # A new run of caller captions is a new caller turn. Grok counts its
    # committed input instead: its captions can arrive after the tool calls
    # of the response to them.
    caller_turns_from_captions = True
    # The voice has its own status tool (Grok's check_work), so the status
    # shortcut must not answer a turn that tool already answered.
    has_check_work = False
    # Sent to a provider session that is being replaced on purpose.
    close_event: dict | None = {"type": "session.close"}

    async def send(self, event: dict):
        """Write one event to the provider, or keep it for the next session.
        False when it was dropped."""
        if self.closed:
            return False
        if self.is_live and (self.upstream is None or (self.restoring and event.get("type") != "session.start")):
            return self.hold(event)
        if not self.upstream:
            return False
        did = event.get("delegation_id")
        if did is not None and did in self.stale_delegations:
            # The delegation belonged to a provider session that has since been
            # replaced, so its result goes to the new session as plain commentary.
            event = {**event, "delegation_id": None}
        try:
            await self.upstream.send(json.dumps({k: v for k, v in event.items() if k != EPHEMERAL}))
        except ConnectionClosed:
            self.revoke_control()
            if not self.is_live:
                raise
            # The reader sees the same closure and restores an ordinary call.
            return self.hold(event)
        except OSError:
            self.revoke_control()
            raise
        return True

    def hold(self, event: dict) -> bool:
        """Keep a non-audio event for the next provider session. Whether it was.

        An ephemeral event (a spoken progress line) is dropped: replayed after
        the reconnect it would say "still working" after the work finished, and
        ahead of the result that is held with it.
        """
        if event.get("type") in ("session.input_audio.append", "session.start"):
            return False
        if event.get(EPHEMERAL):
            logger.info("Voice %s dropped a progress note that could not be sent", self.session_id)
            return False
        if len(self.held) >= MAX_HELD_EVENTS:
            self.held.popleft()
            logger.warning("Voice %s dropped a held provider event while reconnecting", self.session_id)
        self.held.append(event)
        return True

    async def send_held(self):
        # Drain a snapshot: an event that fails again is held for the next session.
        pending = list(self.held)
        self.held.clear()
        for event in pending:
            await self.send(event)

    async def emit(self, event: dict):
        if not self.closed:
            async with self.send_lock:
                await self.websocket.send_json(event)

    def _control_pause(self, *, noise=False) -> None:
        self.lease.pause()
        # Delegation advances delegated_seq before the storage write. Do not
        # mistake a command in that gap for an empty noise-only utterance.
        self._control_from_seq = self.delegated_seq
        # Captions have no reliable correspondence to the latest mic onset.
        # Only audio can move the hold deadline; a late aside from a previous
        # utterance must never shorten it. Real corrections use delivery instead.
        if noise:
            self._control_wait_until = time.monotonic() + HOLD_UNANSWERED_S
        delay = max(SETTLE_QUIET_S, self._control_wait_until - time.monotonic())
        self._control_settle_after(delay, self.lease.revision)

    def _control_settle_after(self, delay: float, revision: int) -> None:
        if self._control_timer:
            self._control_timer.cancel()
        self._control_timer = asyncio.get_running_loop().call_later(delay, self._settle_control, revision)

    def _settle_control(self, revision: int) -> None:
        # The provider doesn't necessarily emit a response for a cough or
        # acknowledgement. Wait out continuous audio and classify the whole
        # utterance, not its first caption ("okay ... no, remove that").
        if self.closed or self.lease is None or self.lease.revision != revision:
            return
        if time.monotonic() - self._last_voiced_at < SETTLE_QUIET_S or getattr(self, "speech_active", False):
            self._control_settle_after(SETTLE_QUIET_S, revision)
            return
        remaining = self._control_wait_until - time.monotonic()
        if remaining > 0:
            self._control_settle_after(remaining, revision)
            return
        if self.settling or self.delegated_seq > self._control_from_seq:
            return  # The handoff now decides whether the words were a request.
        entries = (e for e in self.transcript if e["seq"] > self._control_from_seq and not e.get("typed"))
        if only_control_asides(entries):
            self.lease.continue_work(revision)

    def revoke_control(self) -> None:
        if self._control_timer:
            self._control_timer.cancel()
            self._control_timer = None
        if self.lease is not None:
            self.lease.close()

    async def close(self):
        self.revoke_control()
        if self.closed:
            return
        self.closed = True
        self.connected = False
        self.closed_event.set()
        self.api_key = ""
        if self.upstream:
            try:
                await self.upstream.close()
            except Exception:  # A dead provider socket must not block hang-up.
                logger.debug("Voice %s: provider socket close failed", self.session_id, exc_info=True)
        try:
            if self.inactive_for is not None:
                # Recoverable: the browser may reopen the call (#741).
                await self.websocket.close(code=BROWSER_SILENT_CLOSE_CODE, reason=BROWSER_SILENT_CLOSE_REASON)
            else:
                await self.websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass

    def _is_mid_thought_backchannel(self) -> bool:
        """The reply so far is only a listening sound inside the caller's thought.

        A caller who had just asked a question may have been answered "Yeah.",
        so only speech that did not end in a question is joined.
        """
        user = self.pending["user"].rstrip()
        return bool(user) and not is_noise(user) and not user.endswith("?") and is_backchannel(self.pending["assistant"])

    async def flush(self, *, keep_reply: bool = False):
        """Store the pending exchange as one voice turn.

        ``keep_reply`` stores only the caller's words and keeps a reply that is
        still being spoken pending, so a handoff never cuts it in two (#1798).
        """
        # Checkpoint, handoff and speaker changes can flush concurrently. Keep
        # their durable turns in arrival order, including during barge-in.
        async with self.flush_lock:
            user, assistant = self.pending["user"], self.pending["assistant"]
            if keep_reply:
                assistant = ""
                self.pending = {"user": "", "assistant": self.pending["assistant"]}
            else:
                self.pending = {"user": "", "assistant": ""}
                self.reply_starts, self.reply_timed = [], True
            await self._store(user, assistant, new_reply=not keep_reply)

    async def _store(self, user: str, assistant: str, *, new_reply: bool) -> None:
        """Record one exchange; the caller holds ``flush_lock``."""
        from app.core.turn_recorder import record_voice_exchange
        typed, self.pending_typed = self.pending_typed, False
        uploads, self.pending_uploads = self.pending_uploads, []
        if typed:  # The marker is for the chat agent; the record keeps the words.
            user = user.strip().removeprefix(TYPED_MESSAGE_PREFIX)
        if is_noise(user):
            user = ""  # Breath or background sound, not something the caller said.
        if user or assistant:
            self.caption_ids["user"] += 1
            if new_reply:
                self.caption_ids["assistant"] += 1
            if self.remote_owner:
                return  # A mirror is read-only; the owner records the request.
            await record_voice_exchange(self.session_id, user or None, assistant or None, model=self.config["model"],
                                        user_source="typed" if typed else "voice",
                                        **({"upload_paths": uploads} if uploads else {}))

    def _reply_cut(self, start_ms: float | None) -> int | None:
        """Where the pending reply starts to come after caller words at ``start_ms``.

        GPT Live transcribes the caller late: the voice often answers (and
        its transcript arrives) before the words it is answering do. Both
        transcripts carry times on one session timeline, so the fragments that
        start at or after the caller's words belong after them (#1798). None
        when the whole reply came first, or when there is no timing to go by.
        """
        if start_ms is None or not self.reply_timed:
            return None
        return next((at for begins, at in self.reply_starts if begins >= start_ms), None)

    async def _store_before(self, start_ms: float | None) -> bool:
        """Store what was said before late caller words; keep the rest of the reply.

        Returns False when the caller's words came after the whole pending
        reply (a normal next exchange, or a barge-in), which the caller of
        this method flushes as before.
        """
        async with self.flush_lock:
            cut = self._reply_cut(start_ms)
            if cut is None:
                return False
            if cut:
                user, before = self.pending["user"], self.pending["assistant"][:cut]
                self.pending = {"user": "", "assistant": self.pending["assistant"][cut:]}
                self.reply_starts = [(begins, at - cut) for begins, at in self.reply_starts if at >= cut]
                await self._store(user, before, new_reply=True)
            return True

    def is_quiet(self) -> bool:
        """A natural pause: nobody is mid-sentence, so a held note may be spoken."""
        if self.settling is not None or self.restoring:
            return False
        gap = PAUSE_AFTER_CALLER_S if self.last_caption_role == "user" else PAUSE_QUIET_S
        return time.monotonic() - self.last_caption_at >= gap

    def approval_waiting(self) -> bool:
        approvals = getattr(self.progress, "approvals", None)
        return bool(approvals is not None and approvals.awaiting)

    def listen_for_approval(self, *, now: bool = False) -> None:
        """Hear the caller's answer once their turn is over (see APPROVAL_SETTLE_S)."""
        if now:
            self.approval_now = True
        if self.approval_task is None or self.approval_task.done():
            self.approval_task = asyncio.create_task(self._approval_listener())

    async def _approval_listener(self) -> None:
        try:
            while (not self.approval_now
                   and time.monotonic() - self.last_user_caption_at < APPROVAL_SETTLE_S):
                await asyncio.sleep(0.1)
        finally:
            self.approval_now = False
        await self.hear_approval()

    async def hear_approval(self):
        """Give the caller's words since the question to the approval desk, once.

        Only caller captions count: the voice's own speech, typed text and
        work updates never reach the desk.
        """
        async with self.approval_lock:
            if not self.approval_waiting():
                return None
            marker = self.progress.approvals.current.marker or 0
            entries = [e for e in self.transcript if e["role"] == "user" and e.get("seq", 0) > marker
                       and e.get("seq") not in self.approval_consumed and not e.get("typed")]
            text = "".join(e["text"] for e in entries).strip()
            if not text:
                return None
            self.approval_consumed.update(e["seq"] for e in entries)
            # The decision is recorded the moment the desk hears it, so store
            # the caller's answer first: otherwise the hold rules can keep it
            # pending until hang-up, after the "Authorized" row (#1798).
            await self.flush(keep_reply=True)
            first = entries[0]
            replied = any(self._after(e, first) for e in self.transcript if e["role"] == "assistant")
            try:
                return await self.progress.hear(text, replied=replied)
            except Exception:  # noqa: BLE001 - a failed answer must not end the call
                logger.warning("Voice %s: spoken approval failed", self.session_id, exc_info=True)
                return None

    @staticmethod
    def _after(entry: dict, first: dict) -> bool:
        """``entry`` was spoken after ``first``: by the session timeline when
        both carry it, since GPT Live transcribes the caller late; else by
        arrival."""
        if entry.get("start_ms") is not None and first.get("start_ms") is not None:
            return entry["start_ms"] >= first["start_ms"]
        return entry.get("seq", 0) > first.get("seq", 0)

    async def answer_status(self, delegation_id: str | None, turn: int | None = None) -> None:
        """Answer "what are you working on" from the app's task state; no chat turn."""
        from app.core import voice_status
        if turn is not None:
            self.status_told_turn = turn
        status = await run_sync(voice_status.work_status, self.session_id)
        sentence = voice_status.status_sentence(status)
        if self.progress is not None:
            sentence = self.progress.with_last_reply(sentence, status)
        for content in commentary_chunks(STATUS_NOTE + sentence, self.append_bytes):
            await self.send({"type": "session.commentary.append", "delegation_id": delegation_id, "content": content})

    async def stop_work(self, delegation_id: str | None) -> None:
        """Carry out a spoken "stop" now; it never waits in the chat as a message."""
        from app.core import voice_stop
        _stopped, note = await voice_stop.carry_out(self.session_id, self.submitting, self.progress,
                                                    api_user_id=self.api_user_id)
        for content in commentary_chunks(note, self.append_bytes):
            await self.send({"type": "session.commentary.append", "delegation_id": delegation_id, "content": content})
        # The chat shows who stopped it now, not at the next checkpoint.
        await self.flush(keep_reply=True)

    async def caption(self, role: str, delta: str, offset: int = 0, *, start_ms: float | None = None,
                      response_id: str | None = None, item_id: str | None = None,
                      typed_uploads: list[str] | None = None, typed: str | None = None):
        """One transcript fragment. ``start_ms`` is where it starts on the
        provider session's timeline (GPT Live), None when unknown. Provider
        response/item ids distinguish new assistant utterances from word pieces.
        ``typed_uploads`` (even empty) marks ``delta`` as text typed into the
        call, with the files it carries. ``typed`` is a typed message's request
        key: its entry is handed off by the typed path alone (see
        :meth:`receive_text`), never by a spoken one."""
        if not delta:
            return
        # Stamp the caption before any flush can yield to a new interruption.
        # Captions are also a fallback when there was no distinct mic onset.
        stamp = {}
        if (self.lease is not None and role == "user" and typed_uploads is None
                and typed is None and not is_noise(delta)):
            if start_ms is not None:
                if start_ms < self._last_speech_ms:
                    return  # A late fragment of an earlier utterance.
                self._last_speech_ms = start_ms
            self._control_pause()
            stamp["speech_revision"] = self.lease.revision
        if role == "assistant" and self.last_caption_role == "user" and self.approval_waiting():
            # The voice is replying, so GPT Live heard the end of the caller's turn.
            self.listen_for_approval(now=True)
        # Pending text is always the caller's words followed by the reply, so
        # one stored exchange never reverses speech that came before a
        # barge-in. When the caller speaks again after a reply, store that
        # exchange first. The exception is a listening sound ("Mm-hmm.")
        # between two parts of one thought: drop it and keep the caller's
        # words together as one request.
        if role == "user" and self.last_caption_role == "assistant":
            if self._is_mid_thought_backchannel():
                self.pending["assistant"] = ""
                self.reply_starts, self.reply_timed = [], True
                self.caption_ids["assistant"] += 1
                self.listening_sounds.extend(
                    {**e, "listening": True} for e in self.transcript if e["role"] == "assistant" and e.get("seq", 0) > self.last_user_seq)
                self.transcript = deque(
                    (e for e in self.transcript if not (e["role"] == "assistant" and e.get("seq", 0) > self.last_user_seq)),
                    maxlen=self.transcript.maxlen,
                )
                if not self.pending["user"][-1:].isspace() and not delta[:1].isspace():
                    delta = " " + delta
            elif not await self._store_before(start_ms):
                await self.flush()
        new_utterance = False
        if role == "assistant":
            ids = (response_id, item_id)
            new_utterance = any(previous is not None and current is not None and previous != current
                                for previous, current in zip(self.last_assistant_caption_ids, ids))
            self.last_assistant_caption_ids = tuple(
                current if current is not None else previous
                for previous, current in zip(self.last_assistant_caption_ids, ids)
            )
        pending = self.pending[role]
        if pending and not pending[-1].isspace() and not delta[:1].isspace() and (
            new_utterance or (_SENTENCE_END.search(pending) and delta[:1].isupper())
        ):
            # Provider response/item boundaries need a separator even without
            # sentence punctuation or an initial capital (#746). Keep the
            # existing sentence-based fallback too (#1798).
            delta = " " + delta
        if role == "user":
            # GPT Live heard the caller, so the microphone path works (#1824).
            self.heard += 1
            self.last_heard_at = time.monotonic()
            self.heard_this_session = True
            self.unheard_voiced_s = 0.0
            if self.caller_turns_from_captions and self.last_caption_role != "user":
                self.caller_turn += 1
        self.last_caption_role = role
        self.transcript_seq += 1
        self.transcript.append({"role": role, "text": delta, "offset_ms": offset, "start_ms": start_ms,
                                "session": self.reconnects, "at": time.monotonic(), "seq": self.transcript_seq, **stamp, **({"typed": typed} if typed else {})})
        if role == "assistant":
            if start_ms is None:
                self.reply_timed = False
            else:
                self.reply_starts.append((start_ms, len(self.pending["assistant"])))
        if typed_uploads is not None:
            # Set with the words, after any flush above and before the length
            # flush below: whichever flush stores these words carries them.
            self.pending_typed, self.pending_uploads = True, typed_uploads
        self.pending[role] += delta
        self.last_caption_at = time.monotonic()
        if role == "user":
            self.last_user_caption_at = self.last_caption_at
            self.last_user_seq = self.transcript_seq
            if self.progress is not None:
                # "Only tell me when it's done" mutes spoken progress at once,
                # before a progress line could follow it.
                self.progress.heard(self.pending["user"])
            if self.approval_waiting():
                self.listen_for_approval()
        await self.emit({"type": "caption", "role": role, "id": f"{role}:{self.caption_ids[role]}", "delta": delta})
        # Live has no authoritative transcript turn-end event. Segment long
        # captions for display/storage only; never infer a task boundary here.
        if len(self.pending[role]) >= 2000:
            await self.flush()

    async def run_delegation(self, delegation_id: str | None, entries=None, *, file_note: str = "",
                             uploads: dict | None = None, request_key: str | None = None):
        """Hand the caller's words to the chat agent. ``request_key`` names the
        request for the forwarded command id when it has no ``delegation_id``."""
        try:
            # Keep the read loop free. Group partial captions into readable
            # turns; the Live delegation event itself carries no task text.
            entries = list(self.transcript if entries is None else entries)
            conversation = []
            for entry in entries:
                if conversation and conversation[-1]["role"] == entry["role"]:
                    conversation[-1]["text"] += entry["text"]
                else:
                    conversation.append({"role": entry["role"], "text": entry["text"]})
            context = LIVE_CONTEXT_OPENER + "".join(
                f"{entry['role']}: {entry['text'].strip()}\n" for entry in conversation
            ) + file_note
            if not any(e["role"] == "user" and not is_noise(e["text"]) for e in conversation):
                # Noise, a breath or an empty transcript: no request for the
                # chat agent, and nothing worth saying aloud either.
                await self.send({"type": "session.thinking.append", "delegation_id": delegation_id,
                                 "content": NO_REQUEST_NOTE})
                return
            # Store the request before the chat turn starts, but not the reply
            # the voice is speaking right now: it is stored whole once spoken.
            await self.flush(keep_reply=True)
            # The caller's own words: what an owning worker records (#700).
            spoken = " ".join(e["text"].strip() for e in conversation
                              if e["role"] == "user" and not is_noise(e["text"])).strip().removeprefix(TYPED_MESSAGE_PREFIX)
            from app.core.voice_remote import command_id
            command = command_id(self.call_key, request_key or delegation_id)
            extra = {"uploads": uploads} if uploads else {}
            if self.api_user_id:
                extra["api_user_id"] = self.api_user_id
            # A typed correction has its own task stamp, not a microphone
            # transcript. Never apply it to a replacement call or desktop.
            correction = entries[0].get("desktop_correction") if entries else None
            if correction:
                lease, revision = correction
                if lease is not self.lease:
                    raise ValueError("Desktop control ended before delivery.")
                lease.require_current(revision)
                extra["lease"] = lease
            elif (self.lease is not None and uploads is None and not file_note
                    and not any(e.get("typed") for e in entries)):
                revision = next((e["speech_revision"] for e in reversed(entries)
                                 if "speech_revision" in e), None)
                if revision is not None:
                    self.lease.require_current(revision)
                    self._last_voiced_at = float("-inf")
                    if self._control_timer:
                        self._control_timer.cancel()
                    extra["lease"] = self.lease
            if self.progress is not None:
                followed = []

                async def submitted(turn_id):
                    followed.append(turn_id)
                    await self.progress.submitted(turn_id, delegation_id)
                result = await delegate_to_selected_model(self.session_id, context, on_submitted=submitted,
                                                          spoken=spoken, command=command, caller=self.caller,
                                                          **extra)
                if not result and followed:
                    return  # Progress and final results arrive on the event stream.
                if not result:
                    # The owning worker took it but named no turn, so no
                    # events will follow for this request (#706).
                    from app.core.voice_remote import SENT_NOTE
                    result = SENT_NOTE
            else:
                result = await delegate_to_selected_model(self.session_id, context, spoken=spoken, command=command,
                                                          caller=self.caller, **extra)
            # Live appends have a 500-token ceiling. <=400 UTF-8 bytes is a
            # conservative bound even without the provider's tokenizer.
            for content in commentary_chunks(result or "The chat task returned no result.", self.append_bytes):
                await self.send({"type": "session.commentary.append", "delegation_id": delegation_id, "content": content})
        except Exception:
            logger.exception("Voice delegation failed for %s", self.session_id)
            await self.send({"type": "session.commentary.append", "delegation_id": delegation_id,
                             "content": "The delegated task failed. No successful result was returned."})

    def start_handoff(self, work) -> None:
        """Run ``work``, a handoff to the chat, in its own task."""
        self.delegation_task = task = asyncio.create_task(work)
        _workers.add(task)
        task.add_done_callback(_workers.discard)
        self.submitting[task] = None
        task.add_done_callback(lambda done: self.submitting.pop(done, None))

    def as_heard(self, entries: list[dict], since: int) -> list[dict]:
        """``entries``, all after ``since``, with the voice's listening sounds
        back in: one can be the answer that ends what the caller said."""
        return sorted([*entries, *(e for e in self.listening_sounds if e["seq"] > since)], key=lambda e: e.get("seq", 0))

    def late_words_wait(self) -> float:
        """How long a handoff opened now waits for words not transcribed yet."""
        entries = self.as_heard([e for e in self.transcript if e.get("seq", 0) > self.delegated_seq
                                 and not e.get("typed")], self.delegated_seq)
        heard = [e for e in _spoken_order(entries) if e["text"].strip()]
        if heard and heard[-1]["role"] == "user":
            # "Stop" can be the start of "Stop the dev server."
            return 0.0 if _finished(_caller_thoughts(entries)[-1]) else SETTLE_QUIET_S
        if any(e["role"] == "user" for e in heard) and time.monotonic() - self.last_caption_at <= SETTLE_QUIET_S:
            return SETTLE_QUIET_S  # The voice just spoke, most likely in answer to those words.
        return LATE_WORDS_WAIT_S  # Nothing heard, or only words answered a while ago.

    async def await_late_words(self) -> None:
        heard, deadline = self.last_user_seq, time.monotonic() + self.late_words_wait()
        while self.last_user_seq == heard and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def settle_speech(self):
        """Wait briefly for the caller's transcript to go quiet.

        Live opens a handoff when it decides the request is complete, but the
        last words' transcript can still be in flight, and the caller may carry
        on. Waiting keeps the whole request in one chat turn.
        """
        deadline = time.monotonic() + SETTLE_MAX_S
        while True:
            now = time.monotonic()
            remaining = min(SETTLE_QUIET_S - (now - self.last_user_caption_at), deadline - now)
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    async def dispatch_when_settled(self):
        try:
            await self.await_late_words()
            await self.settle_speech()
        finally:
            ids, self.settling = self.settling or [], None
        turn = self.settling_turn
        # Capture only speech since the previous handoff. The chat already
        # owns the earlier history, and typed messages go on their own path.
        before = self.delegated_seq
        entries = [e for e in self.transcript if e.get("seq", 0) > before and not e.get("typed")]
        self.delegated_seq = self.transcript_seq
        for extra in ids[1:]:
            try:
                await self.send({"type": "session.thinking.append", "delegation_id": extra, "content": MERGED_REQUEST_NOTE})
            except Exception:
                logger.warning("Voice could not acknowledge a combined handoff for %s", self.session_id)
        # An answer to a waiting approval question is the app's to decide from
        # the caller's words; it is never sent to the chat agent as a request.
        if self.approval_waiting():
            await self.hear_approval()
        if any(e.get("seq") in self.approval_consumed for e in entries):
            entries = [e for e in entries if e.get("seq") not in self.approval_consumed]
            if not any(e["role"] == "user" and not is_noise(e["text"]) for e in entries):
                await self.send({"type": "session.thinking.append", "delegation_id": ids[0],
                                 "content": APPROVAL_ANSWER_NOTE})
                return
        if self.converted_seq is not None and self.converted_seq == before and not any(
                e["role"] == "user" and not is_noise(e["text"]) for e in entries):
            # check_work already handled these words (Grok): one request, one turn.
            await self.send({"type": "session.thinking.append", "delegation_id": ids[0],
                             "content": self.converted_note})
            return
        from app.core.voice_stop import is_stop_request
        spoken = newest_utterance(self.as_heard(entries, before))  # Older words are context, not the request.
        if is_stop_request(spoken):
            await self.stop_work(ids[0])
            return
        if self.progress is not None:
            from app.core.voice_status import is_status_question
            status = is_status_question(spoken)
            already_told = self.has_check_work and self.status_told_turn == turn and (status or not spoken.strip())
            if self.lease is not None and (already_told or status):
                if not only_control_asides(entries):
                    # A status question after an instruction cannot consume it.
                    await self.run_delegation(ids[0], entries)
                    return
                revision = next((e["speech_revision"] for e in reversed(entries) if "speech_revision" in e), None)
                if revision == self.lease.revision:
                    # This handoff consumed only asides. The same quiet check
                    # still applies: the question's caption may itself be late.
                    self._control_from_seq = self.delegated_seq
                    self._control_settle_after(SETTLE_QUIET_S, revision)
            if already_told:
                # check_work answered this caller turn's status question (and
                # spent its words): close the handoff quietly.
                await self.send({"type": "session.thinking.append", "delegation_id": ids[0],
                                 "content": STATUS_TOLD_NOTE})
                return
            if status:
                # A quick status question reads the app's task state directly.
                await self.answer_status(ids[0], turn)
                return
        await self.run_delegation(ids[0], entries)

    async def upstream_frames(self):
        if self.first_frame is not None:
            yield self.first_frame
            self.first_frame = None
        async for frame in self.upstream:
            yield frame

    async def prime_fal(self):
        """Warm the model with silence before inviting the user to speak.

        A cold GPU can take tens of seconds. Sending live microphone audio
        during that interval would leave a long, stale speech backlog.
        """
        import msgpack
        async def silence():
            for _ in range(150):
                await self.upstream.send(msgpack.packb({
                    "audio": bytes(3840), "voice": self.config["voice"],
                    "prompt": self.options["instructions"] or PERSONAPLEX_INSTRUCTIONS,
                }))
                await asyncio.sleep(.08)
        task = asyncio.create_task(silence())
        try:
            self.first_frame = await asyncio.wait_for(self.upstream.recv(), 60)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def receive_upstream(self):
        try:
            await self._read_provider()
        finally:
            self.revoke_control()

    async def _read_provider(self):
        import msgpack
        first = True
        async for raw in self.upstream_frames():
            if first:
                logger.info("Voice %s received its first provider frame (%d bytes)", self.session_id, len(raw))
                first = False
            self.provider_events += 1
            self.last_provider_at = time.monotonic()
            if self.is_live:
                event = json.loads(raw)
                kind = event.get("type")
                if kind == "session.output_audio.delta":
                    audio = base64.b64decode(event.get("delta") or "", validate=True)
                    if audio:
                        await self.send_audio(audio)
                elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                    role = "user" if kind == "session.input_transcript.delta" else "assistant"
                    start = event.get("start_ms")
                    await self.caption(role, event.get("delta") or "", event.get("end_ms") or 0,
                                       start_ms=start if isinstance(start, (int, float)) and not isinstance(start, bool) else None,
                                       response_id=event.get("response_id"), item_id=event.get("item_id"))
                elif kind == "session.instructions.appended" and self.opening_event_id and event.get("client_event_id") == self.opening_event_id:
                    self.opening_event_id = None
                    await self.send({"type": "session.commentary.append", "delegation_id": None,
                                     "content": "Begin the conversation now, following the instructions provided."})
                elif kind == "session.delegation.created":
                    if self.options.get("delegation_type", "client") == "responses" and not self.config.get("conversation_surface"):
                        continue  # Provider-owned: never also dispatch an app worker.
                    delegation = event.get("delegation") or {}
                    did = delegation.get("id")
                    if not isinstance(did, str) or not did or did in self.delegations:
                        continue
                    self.delegations.add(did)
                    if len(self.delegations) > 200:
                        raise ValueError("Voice delegation limit reached; start a new call.")
                    if self.settling is not None:
                        # Another handoff while the caller's words are still
                        # settling is the same request: one chat turn for both.
                        self.settling.append(did)
                    elif len(_workers) >= 8:
                        await self.send({"type": "session.commentary.append", "delegation_id": did,
                                         "content": "Too much work is already running to take this request. Ask the user to repeat it once the current work finishes."})
                    else:
                        self.settling, self.settling_turn = [did], self.caller_turn
                        self.start_handoff(self.dispatch_when_settled())
                elif kind in ("error", "session.error"):
                    raise ValueError(str((event.get("error") or {}).get("message") or "The Live API rejected an event."))
                elif kind == "session.closed":
                    self.provider_close_reason = str(event.get("reason") or (event.get("session") or {}).get("reason") or "")
                    return
            else:
                event = msgpack.unpackb(raw, raw=False) if isinstance(raw, bytes) else json.loads(raw)
                if event.get("error"):
                    raise ValueError("fal.ai rejected the audio stream.")
                audio = event.get("audio")
                if isinstance(audio, str):
                    audio = base64.b64decode(audio, validate=True)
                if audio:
                    await self.send_audio(audio)
                await self.caption("assistant", event.get("text") or "")

    async def send_audio(self, audio: bytes) -> None:
        """Pass provider speech to the browser, counting it for the health log."""
        async with self.send_lock:
            await self.websocket.send_bytes(audio)
        self.out_frames += 1
        self.out_bytes += len(audio)
        now = time.monotonic()
        self.last_out_at = now
        if not self.output_carries_silence or audible(audio):
            self.last_audible_out_at = now

    async def _admit_text_uploads(self, event: dict, text: str) -> tuple[list[str], str, dict | None]:
        """Check typed attachments as a chat send's are; raises to refuse the send.

        Returns the paths to record, a note naming any file the words do not
        mention (the chat agent still has to be told), and the turn fields a
        chat send would carry for them, so the turn runs the same checks and
        another worker running this conversation gets the files.
        """
        from app.core import upload_transfer

        paths, references = event.get("upload_paths") or [], event.get("upload_references") or []
        if not paths and not references:
            return [], "", None
        if not isinstance(paths, list) or not isinstance(references, list) or len(paths) + len(references) > MAX_TEXT_UPLOADS:
            raise upload_transfer.UploadLiftError("Invalid attachment list.")
        if not all(isinstance(path, str) and path for path in paths):
            raise upload_transfer.UploadLiftError("Invalid attachment path.")
        row = await run_sync(database.get_session, self.session_id)
        local, references = await run_sync(upload_transfer.partition_upload_paths, paths, row, references=references)
        recorded = local + [reference["path"] for reference in references]
        uploads: dict = {"upload_paths": recorded}
        if references:
            uploads["upload_references"] = references
        if not self.remote_owner:
            # As the turn itself will: the send is refused here, with the draft
            # kept, instead of being accepted and failing or losing the file.
            await run_sync(upload_transfer.admit_turn_uploads, uploads, row)
            unmentioned = [path for path in recorded if "@" + path not in text]
            return recorded, attachment_note(unmentioned) if unmentioned else "", uploads
        if local:
            uploads["upload_blob_ids"] = await run_sync(
                upload_transfer.lift_send_uploads, local, row.get("project_id"), self.session_id)
        return recorded, "", uploads

    async def direct_correction(self, text: str) -> bool:
        return False

    async def receive_text(self, raw: str):
        """Admit user input only, never browser-supplied provider/tool events."""
        import re

        from app.core.voice_video import MAX_FRAME_MESSAGE_BYTES
        # JSON escaping may expand each text byte to a six-byte \uXXXX escape.
        size = len(raw.encode("utf-8"))
        oversized = size > MAX_TEXT_BYTES * 6 + MAX_TEXT_UPLOAD_BYTES + 512
        # Only a video frame may be larger, and only on a call that has video.
        if oversized and (self.video is None or size > MAX_FRAME_MESSAGE_BYTES):
            raise ValueError("Voice text frame is too large.")
        event = json.loads(raw)
        if isinstance(event, dict) and isinstance(event.get("type"), str) and event["type"].startswith("video."):
            # Engines without video ignore these, as an older server would.
            if self.video is not None:
                await self.video.handle(event)
            return
        if oversized:
            raise ValueError("Voice text frame is too large.")
        if (isinstance(event, dict) and set(event) == {"type", "enabled", "task"}
                and event["type"] == "pc_audio" and isinstance(event["enabled"], bool)):
            task = getattr(self.lease, "task", None)
            if task and task.voice is self and task.audio_id and task.audio_id == event["task"]:
                await task.set_pc_audio(event["enabled"])
            else:
                await self.emit({"type": "pc_audio_task", "task": None})
            return
        if (isinstance(event, dict) and set(event) == {"type", "enabled"}
                and event["type"] == "pc_audio" and isinstance(event["enabled"], bool)
                and getattr(self.lease, "direct", False) and not getattr(self.lease, "task", None)):
            await self.set_pc_audio(event["enabled"])
            return
        if isinstance(event, dict) and set(event) == {"type", "stats"} and event["type"] == "client_stats":
            # The browser's playback and microphone figures, for the health log only.
            self.client_stats = sanitize_client_stats(event["stats"])
            page_event = self.client_stats.get("event")
            if page_event or self.browser_gap >= BROWSER_GAP_LOG_S:
                # A page lifecycle report (#741): says whether a silence was the
                # page being hidden/frozen or the device going offline.
                logger.info("Voice %s: browser page %s after %.0f s without data; %s", self.session_id,
                            f"event {page_event}" if page_event else "report", self.browser_gap,
                            self.page_state())
            return
        if (not isinstance(event, dict) or not {"type", "id", "text"} <= set(event)
                or set(event) - {"type", "id", "text", "upload_paths", "upload_references"}
                or event["type"] != "input_text" or not isinstance(event["id"], str)
                or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", event["id"])
                or not isinstance(event["text"], str)):
            raise ValueError("Only PCM audio frames or user text are accepted.")
        text, identity = event["text"].strip(), event["id"]
        async def reject(message):
            await self.emit({"type": "text.rejected", "id": identity, "message": message})
        if not text or len(event["text"].encode("utf-8")) > MAX_TEXT_BYTES:
            await reject("Voice messages must contain text and be at most 16,000 bytes. Your draft has been kept.")
            return
        if getattr(self.lease, "direct", False) and not getattr(self.lease, "task", None):
            if event.get("upload_paths") or event.get("upload_references"):
                await reject("Send attachments after ending computer control. Your draft has been kept.")
                return
            if identity not in self.typed_ids:
                if not await self.direct_correction(text):
                    await reject("Could not send the correction. Your draft has been kept.")
                    return
                self.typed_ids[identity] = None
                while len(self.typed_ids) > MAX_TYPED_IDS:
                    del self.typed_ids[next(iter(self.typed_ids))]
            await self.emit({"type": "text.accepted", "id": identity})
            return
        if not self.is_live or (self.options.get("delegation_type", "client") == "responses" and not self.config.get("conversation_surface")):
            await reject("This voice engine does not support text or attachments. End the call to send your draft in chat.")
            return
        key = "typed-" + identity
        if key not in self.typed_ids:
            if len(_workers) >= 8:
                await reject("The voice backend is busy. Keep your draft and try again shortly.")
                return
            try:
                recorded, file_note, uploads = await self._admit_text_uploads(event, text)
            except Exception as exc:  # noqa: BLE001 — refuse the send, keep the call
                logger.warning("Voice: refused typed attachments on %s: %s", self.session_id, exc)
                await reject("These attachments could not be sent with this call. Your draft has been kept.")
                return
            # Typed requests reuse the existing same-session delegation
            # path, not a guessed provider text event or a second conversation.
            await self.flush()
            words = "\n\n" + TYPED_MESSAGE_PREFIX + text
            await self.caption("user", words, typed_uploads=recorded, typed=key)
            await self.flush()  # Durable admission before acknowledging/dispatching.
            # A typed message is its own request: its words and files only,
            # under its own key (#1505, #1543). Spoken handoffs, check_work and
            # the approval desk skip its entry, so it is never sent under
            # another request's id or lost to one that settled during the
            # awaits above. Speech stays theirs: this path takes none of it and
            # leaves ``delegated_seq`` alone, so a resend the owner drops as a
            # duplicate never uses up words spoken since.
            # A resent draft is accepted once; typed ids stay out of the
            # provider session's handoff count.
            self.typed_ids[key] = None
            while len(self.typed_ids) > MAX_TYPED_IDS:
                del self.typed_ids[next(iter(self.typed_ids))]
            # Its own command id: the owner of a chat on another worker dedupes
            # by it, so a resend of this message never runs twice (#1543).
            entry = {"role": "user", "text": words}
            if getattr(self.lease, "task", None) and uploads is None and not file_note:
                self.lease.pause()
                entry["desktop_correction"] = (self.lease, self.lease.revision)
            self.start_handoff(self.run_delegation(
                None, [entry], file_note=file_note, uploads=uploads, request_key=key))
        await self.emit({"type": "text.accepted", "id": identity})

    async def receive_browser(self):
        try:
            await self._read_browser()
        finally:
            self.revoke_control()

    async def _read_browser(self):
        audio_bytes = 0
        audio_started = time.monotonic()
        while True:
            message = await self.websocket.receive()
            received_at = time.monotonic()
            self.browser_gap = received_at - self.last_browser_at
            self.last_browser_at = received_at
            if message["type"] == "websocket.disconnect":
                reason = message.get("reason")
                self.browser_close = f"code {message.get('code')}" + (f", reason {reason!r}" if reason else "")
                return
            data = message.get("bytes")
            if data is None:
                await self.receive_text(message.get("text") or "")
                continue
            if not data or len(data) > MAX_FRAME_BYTES or len(data) % 2:
                raise ValueError("Invalid PCM audio frame.")
            if audio_bytes == 0:
                logger.info("Voice %s received microphone PCM (%d bytes)", self.session_id, len(data))
            audio_bytes += len(data)
            if audio_bytes > 48_000 * (time.monotonic() - audio_started + 5):
                raise ValueError("Audio arrived faster than realtime.")
            await self.receive_pcm(data)

    async def receive_pcm(self, data: bytes) -> None:
        import msgpack
        self.count_mic(data)
        if self.is_live:
            await self.send({"type": "session.input_audio.append", "audio": base64.b64encode(data).decode()})
        else:
            await self.upstream.send(msgpack.packb({
                "audio": data, "voice": self.config["voice"],
                "prompt": self.options["instructions"] or PERSONAPLEX_INSTRUCTIONS,
            }))

    async def checkpoint(self):
        while True:
            await asyncio.sleep(10)
            if self.checkpoint_due():
                await self.flush()

    def checkpoint_due(self) -> bool:
        # Speech nobody has answered yet is usually a pause to think; storing
        # it now would split one request into two chat messages.
        unanswered = self.pending["user"] and not self.pending["assistant"]
        # Likewise a reply that stopped mid-sentence is usually still being
        # spoken; storing it now would split one reply into two messages.
        mid_reply = self.pending["assistant"] and not _SENTENCE_END.search(self.pending["assistant"])
        hold = HOLD_UNANSWERED_S if unanswered else HOLD_MID_REPLY_S if mid_reply else 2
        return time.monotonic() - self.last_caption_at >= hold

    def count_mic(self, data: bytes) -> None:
        """Count one microphone frame and watch for a provider that stopped hearing.

        The browser sends gated quiet as exact zeros, so a frame with any
        non-zero sample is speech-level audio.
        """
        now = time.monotonic()
        self.mic_frames += 1
        self.mic_bytes += len(data)
        self.last_mic_at = now
        if data.count(0) == len(data):
            self._last_voiced_at = float("-inf")
            return
        if self.lease is not None:
            # Mic frames are already gated in the browser. Interrupt on the
            # first voiced frame, not every sample of a continuous utterance.
            if now - self._last_voiced_at >= SETTLE_QUIET_S:
                self._control_pause(noise=True)
            self._control_wait_until = now + HOLD_UNANSWERED_S
            self._last_voiced_at = now
        seconds = len(data) / 48_000
        self.mic_voiced_s += seconds
        if self.config["model"] not in LIVE_MODELS or self.restoring:
            return
        if self.last_audible_out_at is not None and now - self.last_audible_out_at < PROVIDER_DEAF_OUTPUT_QUIET_S:
            return  # The voice is talking; its own speech may be what the mic hears.
        self.unheard_voiced_s += seconds
        if (self.heard_this_session and not self.deaf.is_set()
                and self.unheard_voiced_s >= PROVIDER_DEAF_VOICED_S
                and now - self.last_deaf_restart >= PROVIDER_DEAF_COOLDOWN_S):
            logger.warning("Voice %s: GPT Live has not heard %.0f s of speech from the microphone "
                           "(last heard %s); replacing the provider session",
                           self.session_id, self.unheard_voiced_s, _age(now, self.last_heard_at))
            self.last_deaf_restart = now
            self.deaf.set()

    def health_line(self) -> str:
        now = time.monotonic()
        client = " ".join(f"{key}={value}" for key, value in sorted(self.client_stats.items())) or "none"
        return (f"Voice {self.session_id} health: up {int(time.time() - self.started_at)} s; "
                f"mic {self.mic_frames} frames {self.mic_bytes // 1024} KB, last {_age(now, self.last_mic_at)}, "
                f"speech {self.mic_voiced_s:.0f} s, unheard {self.unheard_voiced_s:.0f} s; "
                f"to browser {self.out_frames} frames {self.out_bytes // 1024} KB, last {_age(now, self.last_out_at)}; "
                f"provider events {self.provider_events}, last {_age(now, self.last_provider_at)}; "
                f"heard {self.heard}, last {_age(now, self.last_heard_at)}; "
                f"reconnects {self.reconnects}; client {client}")

    def page_state(self) -> str:
        """The page lifecycle the browser last reported, for the drop log lines (#741)."""
        keys = ("visibility", "online", "last_event", "last_event_age_ms", "freezes", "offlines", "hidden_ms", "muted")
        state = " ".join(f"{key}={self.client_stats[key]}" for key in keys if key in self.client_stats)
        return f"page {state}" if state else "page state not reported"

    async def health(self) -> None:
        """Tell the browser how fresh its microphone audio is; log the call's figures."""
        last_log = time.monotonic()
        while True:
            await asyncio.sleep(HEALTH_PUSH_S)
            now = time.monotonic()
            silent = now - self.last_browser_at
            if silent >= BROWSER_SILENT_END_S:
                # Returning ends the call (run()); close() then uses the
                # recoverable inactivity code, not a plain hangup (#741). The
                # last page report says whether the page was hidden/frozen or
                # the device offline before it went quiet.
                self.inactive_for = int(silent)
                logger.warning("Voice %s: the browser has sent nothing for %d s; the server is ending the call "
                               "(close %d %s, the browser may reconnect); last %s", self.session_id, int(silent),
                               BROWSER_SILENT_CLOSE_CODE, BROWSER_SILENT_CLOSE_REASON, self.page_state())
                return
            mic_age = None if self.last_mic_at is None else now - self.last_mic_at
            try:
                await self.emit({"type": "health",
                                 "mic_age_ms": None if mic_age is None else int(mic_age * 1000),
                                 "mic_frames": self.mic_frames})
            except (RuntimeError, WebSocketDisconnect, OSError):
                if self.lease is not None:
                    self.revoke_control()
                    return
                # Ordinary calls let the browser leg end on its own.
            if now - last_log >= HEALTH_LOG_S:
                last_log = now
                logger.info(self.health_line())
            unmuted = self.client_stats.get("muted") is False
            if unmuted and (mic_age is None or mic_age >= MIC_SILENT_WARN_S):
                if not self.mic_warned:
                    self.mic_warned = True
                    logger.warning("Voice %s: no microphone audio for %s while the caller is unmuted",
                                   self.session_id, "the whole call" if mic_age is None else f"{mic_age:.0f} s")
            elif mic_age is not None and mic_age < MIC_SILENT_WARN_S:
                self.mic_warned = False

    async def start_live(self, history: list[dict]) -> None:
        live_config = live_session_config(self.config, history)
        if self.config.get("conversation_surface"):
            from app.core.voice_bridge import conversation_instructions
            row = await run_sync(database.get_session, self.session_id)
            overlay = await run_sync(conversation_instructions, row, self.lease is not None)
            live_config["instructions"] += "\n\n" + overlay
        await self.send({"type": "session.start", "session": live_config})
        event = json.loads(await asyncio.wait_for(self.upstream.recv(), 20))
        if event.get("type") != "session.started":
            raise ValueError(str((event.get("error") or {}).get("message") or "GPT Live did not start."))
        expires_at = (event.get("session") or {}).get("expires_at")
        self.expires_at = float(expires_at) if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool) else None
        logger.info("Voice %s: GPT Live session started (expires in %s s)", self.session_id,
                    int(self.expires_at - time.time()) if self.expires_at else "unknown")
        self.session_started_at = time.monotonic()
        # A new provider session has heard nothing yet.
        self.heard_this_session = False
        self.unheard_voiced_s = 0.0
        self.deaf.clear()
        note = await self.greeting(history)
        if note:
            # Provider rejection is surfaced by receive_upstream, not silently
            # treated as spoken audio.
            event = live_greeting_event(note)
            self.opening_event_id = event["event_id"]
            await self.send(event)

    async def greeting(self, history) -> str | None:
        """The trigger to speak first on this provider session, or None.

        A fresh call greets, a call into a conversation with history is
        welcomed back, and a renewal, reconnect or reopened audio socket
        (``resumed``) never greets again. A call a
        native client opened (``greet`` False) waits for the caller.
        """
        if self.restoring or self.resumed or not self.config.get("greet", True):
            return None
        from app.core import voice_greeting
        name = await run_sync(voice_greeting.caller_first_name, self.session_id, self.api_user_id)
        return voice_greeting.greeting_note(name, returning=bool(history))

    async def live_history(self, resumed: bool = False) -> list[dict]:
        """The saved conversation as GPT Live start-up history.

        A reconnect rebuilds it from everything stored so far, including this
        call's own exchanges, so the new provider session carries on the talk.
        """
        from app.core.voice_bridge import build_context_seed
        seed = await run_sync(build_context_seed, self.session_id)
        if resumed:
            seed = (seed + "\n\n" if seed else "") + RESUME_NOTE
        return [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": seed}]}] if seed else []

    async def renew_when_due(self):
        """Return when the Live session should be replaced before it expires."""
        expires_at = self.expires_at or 0.0
        if expires_at - time.time() < RENEW_MIN_AGE_S + RENEW_LAST_S:
            await self.closed_event.wait()  # Implausibly short; never churn sessions.
            return
        await asyncio.sleep(max(RENEW_MIN_AGE_S, expires_at - RENEW_LEAD_S - time.time()))
        # Prefer a pause in the conversation over cutting off a sentence.
        while time.time() < expires_at - RENEW_LAST_S and not self.quiet_for_renewal():
            await asyncio.sleep(0.25)

    def quiet_for_renewal(self) -> bool:
        """Whether nobody is speaking, so the provider session can be swapped."""
        return time.monotonic() - self.last_caption_at >= RENEW_QUIET_S

    def _provider_finished(self, reader, done, tasks):
        if self.lease is not None:
            # Never carry desktop authority over a reconnect. Only an original
            # control call must end; a normal Talk task detaches on close.
            dedicated = not getattr(self.lease, "task", None)
            self.revoke_control()
            if dedicated:
                return None
        return None if done & set(tasks) else self.reconnect_reason(reader, done)

    def reconnect_reason(self, reader: asyncio.Task, done: set) -> str | None:
        """Why the provider connection should be restored, or None to end the call."""
        if self.closed or not self.is_live:
            return None
        if reader not in done:
            return "unresponsive" if self.deaf.is_set() else "renew"
        if reader.cancelled():
            return None
        exc = reader.exception()
        if isinstance(exc, ConnectionClosed) and not isinstance(exc, ConnectionClosedOK):
            return "dropped"
        if isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
            return "dropped"
        if exc is None and self.provider_close_reason in PROVIDER_CLOSE_RECONNECT:
            return self.provider_close_reason
        return None

    async def wait_closed(self, delay: float) -> bool:
        try:
            await asyncio.wait_for(self.closed_event.wait(), delay)
        except TimeoutError:
            pass
        return self.closed

    async def discard_upstream(self, old, graceful: bool):
        try:
            async with asyncio.timeout(3):
                if graceful and self.close_event:
                    await old.send(json.dumps(self.close_event))
                await old.close()
        except Exception:  # The old session is being replaced either way.
            logger.debug("Voice %s: closing the replaced provider socket failed", self.session_id, exc_info=True)

    async def connect_provider(self):
        """Open a new provider socket for a renewal or reconnect, on the call's funding."""
        return await connect(self.upstream_url,
                             additional_headers={"Authorization": "Bearer " + self.api_key},
                             open_timeout=RECONNECT_ATTEMPT_S, max_size=2_000_000)

    async def restore_session(self, history: list[dict]):
        upstream = await self.connect_provider()
        if self.closed:
            await upstream.close()
            return
        self.upstream = upstream
        try:
            await self.start_live(history)  # self.restoring: no greeting
        except BaseException:
            self.upstream = None
            await self.discard_upstream(upstream, graceful=False)
            raise

    def is_renewal(self, reason: str) -> bool:
        """A planned renewal, or a provider ending a session that ran its course.

        A session the provider closes as expired soon after it started is
        treated as a failure, so a provider that keeps closing cannot loop.
        """
        if reason == "renew":
            return True
        return reason == "expired" and time.monotonic() - self.session_started_at >= RENEW_MIN_AGE_S

    def count_failure(self) -> int:
        """Record a failure reconnect; return how many fell within RECONNECT_BUDGET_S."""
        now = time.monotonic()
        self.failures.append(now)
        while now - self.failures[0] > RECONNECT_BUDGET_S:
            self.failures.popleft()
        return len(self.failures)

    async def reconnect(self, reason: str, reader: asyncio.Task | None = None) -> None:
        """Replace the provider session and carry the call on.

        Raises VoiceConnectionLost when every attempt fails. Returns early,
        without a new session, when the call is hung up meanwhile.
        """
        if self.video is not None:
            # Video never carries over to a new provider session on its own.
            await self.video.suspend()
        old, self.upstream = self.upstream, None
        self.connected = False
        self.restoring = True
        self.reconnects += 1
        failures = 0 if self.is_renewal(reason) else self.count_failure()
        # Delegations of the old session do not exist in the new one; their
        # results are delivered as plain commentary instead. Only the new
        # session's handoffs count toward the per-session delegation bound.
        for did in self.delegations:
            self.stale_delegations[did] = None
        while len(self.stale_delegations) > MAX_STALE_DELEGATIONS:
            del self.stale_delegations[next(iter(self.stale_delegations))]
        self.delegations = set()
        detail = ""
        if reader is not None and reader.done() and not reader.cancelled() and reader.exception() is not None:
            detail = f" ({describe_close(reader.exception())})"
        elif reason in PROVIDER_CLOSE_RECONNECT:
            detail = f" (provider session.closed, reason {reason})"
        logger.warning("Voice %s: %s connection %s after %d s%s; reconnecting (%d this call)",
                       self.session_id, self.provider_label, reason,
                       int(time.time() - self.started_at), detail, self.reconnects)
        self.provider_close_reason = None
        self.expires_at = None
        # A planned renewal is usually seamless; the caller only sees a
        # reconnect when the connection dropped or a renewal attempt failed.
        announced = reason != "renew"
        if announced:
            await self.tell_browser("reconnecting")
        dropped_at = time.monotonic()
        try:
            if old is not None:
                await self.discard_upstream(old, graceful=reason == "renew")
            if failures > MAX_RECONNECTS:
                raise VoiceConnectionLost(f"Too many reconnects within an hour ({MAX_RECONNECTS}).")
            await self.flush()  # The rebuilt history includes everything said so far.
            history = await self.live_history(resumed=True)
            for attempt, delay in enumerate(RECONNECT_DELAYS, 1):
                if attempt > 1 and time.monotonic() - dropped_at + delay > RECONNECT_WINDOW_S:
                    break  # No new attempt starts after the window.
                if await self.wait_closed(delay):
                    return
                try:
                    async with asyncio.timeout(RECONNECT_ATTEMPT_S):
                        await self.restore_session(history)
                except VoiceReconnectRefused:
                    raise  # Do not hammer a provider that definitely refused the call.
                except Exception as exc:  # noqa: BLE001 - transient failures are retried, bounded
                    self.last_drop = exc
                    logger.warning("Voice %s: reconnect attempt %d failed after %.1f s: %s", self.session_id,
                                   attempt, time.monotonic() - dropped_at, describe_close(exc))
                    if not announced:
                        announced = True
                        await self.tell_browser("reconnecting")
                    continue
                if self.closed:
                    return
                self.restoring = False
                self.connected = True
                logger.info("Voice %s: %s connection restored on attempt %d after %.1f s",
                            self.session_id, self.provider_label, attempt,
                            time.monotonic() - dropped_at)
                if announced:
                    await self.tell_browser("live")
                await self.send_held()
                if self.video is not None:
                    await self.video.announce()  # Shared again only if the caller chooses.
                return
            raise VoiceConnectionLost("Every reconnect attempt failed.") from self.last_drop
        finally:
            self.restoring = False

    async def tell_browser(self, state: str) -> None:
        """Show the caller that the provider connection is being restored.

        Microphone audio the browser sends meanwhile is dropped, not replayed.
        """
        try:
            await self.emit({"type": "status", "state": state})
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass  # The browser leg ends the call on its own.

    async def report_quiet_end(self, *, upstream_ended: bool) -> None:
        """Say who ended a call that stopped without an error (#1671).

        A provider that closes its session cleanly used to reach the browser as
        an ordinary close, which the client could not tell apart from the user
        pressing End. Name the cause in the log and to the browser.
        """
        if upstream_ended:
            logger.info("Voice %s: the provider ended the session", self.session_id)
            try:
                await self.emit({"type": "ended", "reason": "provider-closed"})
            except (RuntimeError, WebSocketDisconnect):
                pass
        elif self.inactive_for is not None:
            # The server's own inactivity end, not a close from the browser (#741).
            logger.info("Voice %s: the server ended the call after %d s with no data from the browser",
                        self.session_id, self.inactive_for)
        else:
            logger.info("Voice %s: the browser closed the audio connection (%s)", self.session_id,
                        self.browser_close or "no close code")

    async def open_upstream(self):
        auth = ("Bearer " if self.is_live else "Key ") + self.api_key
        if not self.is_live:
            self.api_key = ""  # PersonaPlex is never reconnected; Live keeps it to reconnect.
        return await connect(self.upstream_url, additional_headers={"Authorization": auth},
                             open_timeout=45, max_size=2_000_000)

    async def run(self):
        tasks = []
        provider = []
        budget = asyncio.timeout(self.max_seconds)
        try:
            async with budget:
                upstream = await self.open_upstream()
                if self.closed:
                    await upstream.close()
                    return
                self.upstream = upstream
                if self.is_live:
                    history = await self.live_history(resumed=self.resumed)
                    if history:
                        self.transcript.append({"role": "history", "text": history[0]["content"][0]["text"], "offset_ms": 0})
                    if self.options.get("delegation_type", "client") != "responses" or self.config.get("conversation_surface"):
                        from app.core.voice_progress import VoiceProgress
                        approvals = None
                        if self.config.get("conversation_surface"):
                            # Approvals are asked aloud and answered by the caller's voice.
                            from app.core.voice_approval import SpokenApprovals
                            approvals = SpokenApprovals(self.session_id, api_user_id=self.api_user_id,
                                                        marker=lambda: self.transcript_seq,
                                                        owner=self.remote_owner)
                        self.progress = VoiceProgress(self.session_id, self.send, quiet=self.is_quiet,
                                                      approvals=approvals, owner=self.remote_owner,
                                                      append_bytes=self.append_bytes)
                        await self.progress.open()
                    await self.start_live(history)
                else:
                    await self.prime_fal()
                self.connected = True
                # The provider has answered its handshake by now. The health
                # line's "provider events" only counts frames after this, so a
                # call ended in its first seconds read as a provider that never
                # answered (#700); say it here for every engine.
                logger.info("Voice %s: %s connected%s; the call is ready", self.session_id, self.config["model"],
                            f" (forwarding to {self.remote_owner})" if self.remote_owner else "")
                if not self.config.get("conversation_surface"):
                    await run_sync(database.update_session, self.session_id, launched_model=self.config["model"])
                if not self.remote_owner:
                    await run_sync(database.set_session_active, self.session_id, True)
                await self.emit({"type": "ready", "model": self.config["model"], "sample_rate": 24000})
                if self.video is not None:
                    await self.video.announce()
                tasks = [asyncio.create_task(self.receive_browser()), asyncio.create_task(self.checkpoint()),
                         asyncio.create_task(self.health())]
                if self.progress is not None:
                    tasks.append(asyncio.create_task(self.progress.run()))
                while True:
                    reader = asyncio.create_task(self.receive_upstream())
                    provider: list[asyncio.Task] = [reader]
                    if self.is_live and self.expires_at:
                        provider.append(asyncio.create_task(self.renew_when_due()))
                    if self.is_live:
                        # A session that stopped hearing the caller is replaced (#1824).
                        provider.append(asyncio.create_task(self.deaf.wait()))
                    done, _ = await asyncio.wait(tasks + provider, return_when=asyncio.FIRST_COMPLETED)
                    reason = self._provider_finished(reader, done, tasks)
                    if reason:
                        # Hold work notes from now on: one sent to the old
                        # session while it is being closed would be lost.
                        self.restoring = True
                    for task in provider:
                        if task not in done:
                            task.cancel()
                    await asyncio.gather(*provider, return_exceptions=True)
                    if reason:
                        restore = asyncio.create_task(self.reconnect(reason, reader))
                        provider = [restore]
                        done, _ = await asyncio.wait(tasks + provider, return_when=asyncio.FIRST_COMPLETED)
                        if restore in done:
                            restore.result()  # VoiceConnectionLost when every attempt failed.
                            if self.closed:
                                return  # Hung up while reconnecting.
                            continue
                        restore.cancel()
                        await asyncio.gather(restore, return_exceptions=True)
                    for task in done:
                        task.result()
                    ended = reader in done if self.lease is None else bool(done & set(provider))
                    await self.report_quiet_end(upstream_ended=ended)
                    return
        except TimeoutError:
            self.revoke_control()
            if budget.expired():
                from app.core.voice_bridge import registry
                await run_sync(registry.mark_capped, self.session_id, self.max_seconds // 60)
                message = "This call reached its time limit. Start a new call."
            else:
                message = "The voice provider timed out while connecting. Try again."
            await self.emit({"type": "error", "message": message})
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as exc:
            self.revoke_control()
            # The close codes and reasons say which side ended the socket and
            # why ("no close frame received or sent" is a TCP-level drop).
            logger.warning("Voice audio stream failed for %s after %d s: %s", self.session_id,
                           int(time.time() - self.started_at), describe_close(exc))
            # A dropped socket's library text ("no close frame received or
            # sent") means nothing to a caller; name what happened instead.
            message = str(exc)[:300]
            if isinstance(exc, (VoiceConnectionLost, ConnectionClosed, OSError)):
                message = DROPPED_MESSAGE if tasks else CONNECT_FAILED_MESSAGE
            try:
                await self.emit({"type": "error", "message": message})
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass  # The browser leg is gone as well; nobody is left to tell.
        finally:
            self.revoke_control()
            if self.video is not None:
                self.video.close()
            try:
                if self.approval_task is not None:
                    provider.append(self.approval_task)
                for task in tasks + provider:
                    task.cancel()
                await asyncio.gather(*tasks, *provider, return_exceptions=True)
                if tasks:
                    logger.info(self.health_line())  # The call's final figures.
                if self.progress is not None:
                    self.progress.close()
                await self.close()
                await self.flush()
                if calls.get(self.session_id) is self:
                    calls.pop(self.session_id, None)
                    if not self.config.get("conversation_surface") and not self.remote_owner:
                        await run_sync(database.set_session_active, self.session_id, False)
            finally:
                self.finished.set()


async def stop(session_id: str) -> bool:
    call = calls.get(session_id)
    if call:
        await call.close()
    return bool(call)


TAKE_OVER_WAIT_S = 10
_closing: set[asyncio.Task] = set()


async def take_over(session_id: str) -> None:
    """End a session's leftover call so a reconnecting browser can replace it.

    A browser whose audio socket dropped reopens it with ``resume``. The
    server may not have noticed the drop yet (a dead TCP connection can look
    open for minutes, and the browser socket has no keepalive pings), so the
    old call would refuse the new socket and keep its provider session open.
    Waits, bounded, for the old call to store its last words so the new
    provider session's history includes them.
    """
    call = calls.get(session_id)
    if call is None:
        return
    logger.info("Voice %s: a reconnecting browser replaces the previous audio connection", session_id)
    closing = asyncio.create_task(call.close())
    _closing.add(closing)
    closing.add_done_callback(_closing.discard)
    try:
        await asyncio.wait_for(call.finished.wait(), TAKE_OVER_WAIT_S)
    except TimeoutError:
        logger.warning("Voice %s: the previous audio connection did not finish within %d s", session_id, TAKE_OVER_WAIT_S)


def state(session_id: str) -> dict | None:
    call = calls.get(session_id)
    if not call:
        return None
    if call.progress is not None:
        active_tasks = call.progress.active_count
    else:
        active_tasks = int(bool(call.delegation_task and not call.delegation_task.done()))
    # No limit (voice_max_call_minutes 0): max_call_minutes 0, remaining_seconds None.
    remaining = None
    if call.max_seconds is not None:
        remaining = max(call.max_seconds - (time.time() - call.started_at), 0.0)
    return {"active": not call.closed, "connected": call.connected, "started_at": call.started_at,
            "model": call.config["model"], "active_tasks": active_tasks,
            "max_call_minutes": (call.max_seconds or 0) // 60, "remaining_seconds": remaining}
