"""What a generation call does to its inputs, and which models can do it.

One table maps each operation to its output kind, the tools that perform it
and the fal catalog categories (plus an endpoint-ID hint where fal files
several operations under one category). The model picker, the source catalog
and the tools all read it from here, so the card never offers an
image-to-video model to a text-to-video call.

Remembered choices stay per kind and belong to the kind's text operation:
the four text tools (generateImage, generateVideo, generateAudio, textTo3D)
are the ones that use them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    id: str
    kind: str
    label: str
    categories: tuple[str, ...]
    tools: tuple[str, ...] = ()
    # fal files reference and extend endpoints under broad categories;
    # these words in the endpoint ID pick them out.
    id_hints: tuple[str, ...] = ()
    # Subscription accounts generate from a prompt only. A text operation
    # takes every prompt-only (``text-to-*``) category of its kind, as fal
    # adds them (text-to-music, text-to-speech, ...); ``categories`` names
    # the known ones.
    native: bool = False


OPERATIONS: dict[str, Operation] = {op.id: op for op in (
    Operation("text-to-image", "image", "Text to image", ("text-to-image",), ("generateImage",), native=True),
    Operation("edit-image", "image", "Edit image", ("image-to-image",), ("editImage",)),
    Operation("reference-to-image", "image", "Image from references", ("image-to-image",), ("generateWithReference",)),
    Operation("text-to-video", "video", "Text to video", ("text-to-video",), ("generateVideo",), native=True),
    Operation("image-to-video", "video", "Image to video", ("image-to-video",), ("imageToVideo",)),
    Operation("reference-to-video", "video", "Video from references", ("image-to-video", "video-to-video"),
              id_hints=("reference",)),
    Operation("extend-video", "video", "Extend video", ("video-to-video",), ("extendVideo",), id_hints=("extend",)),
    Operation("text-to-audio", "audio", "Text to audio", ("text-to-audio", "text-to-speech"), ("generateAudio",),
              native=True),
    Operation("audio-to-audio", "audio", "Transform audio", ("audio-to-audio",), ("audioToAudio",)),
    Operation("text-to-3d", "3d", "Text to 3D", ("text-to-3d",), ("textTo3D",), native=True),
    Operation("image-to-3d", "3d", "Image to 3D", ("image-to-3d",), ("imageTo3D",)),
)}

TEXT_OPERATION = {op.kind: op.id for op in OPERATIONS.values() if op.native}
# Every paid media tool. All of them pass the resolver's spending admission.
MEDIA_TOOLS = frozenset(tool for op in OPERATIONS.values() for tool in op.tools)


def resolve(kind: str, operation: str | None = None) -> Operation:
    """The named operation for ``kind``, or the kind's text operation.

    Raises ValueError for an unknown operation or one of another kind.
    """
    op = OPERATIONS.get(operation or TEXT_OPERATION.get(kind, ""))
    if op is None or op.kind != kind:
        raise ValueError("Unknown generation operation for this kind.")
    return op


def for_tool(tool_name: str) -> Operation | None:
    """The operation a generation tool performs (``mcp__ai-tools__`` optional)."""
    name = tool_name.rsplit("__", 1)[-1]
    return next((op for op in OPERATIONS.values() if name in op.tools), None)


def fits(op: Operation, category: str | None, endpoint_id: str) -> bool:
    """Whether a fal endpoint performs ``op``. Callers have already kept only
    models of ``op.kind``; an uncategorized endpoint fits nothing."""
    if not category:
        return False
    if op.native:
        if not category.startswith("text-to-"):
            return False
    elif category not in op.categories:
        return False
    endpoint = endpoint_id.casefold()
    return not op.id_hints or any(hint in endpoint for hint in op.id_hints)


# Where a tool puts its source files: each operation's media, and the fields
# most fal models read it from, the preferred one first.
_SOURCES = {
    "edit-image": ("image", ("image_urls", "image_url")),
    "reference-to-image": ("image", ("image_urls", "image_url")),
    "image-to-video": ("image", ("image_url", "image_urls")),
    "image-to-3d": ("image", ("image_url", "image_urls")),
    "extend-video": ("video", ("video_url", "video_urls")),
    "audio-to-audio": ("audio", ("audio_url", "audio_urls")),
}
_MEDIA_WORDS = {
    "image": {"image", "images", "img", "photo", "photos", "picture", "pictures", "frame", "frames"},
    "video": {"video", "videos"},
    "audio": {"audio", "audios", "voice", "song", "speech", "sound"},
}
# A word in an input's name that says it is for another file than the one to
# work on, and what to call that file.
_OTHER_FILE = {
    **dict.fromkeys(("mask", "masks"), "a mask image"), "depth": "a depth map", "pose": "a pose image",
    **dict.fromkeys(("end", "last", "tail"), "a last frame"), "middle": "frames in between",
    "texture": "a texture image", "style": "a style image", "structure": "a structure image", "control": "a control image",
    **dict.fromkeys(("garment", "clothing", "clothes"), "a garment image"), "background": "a background image", "city": "a background image",
    **dict.fromkeys(("back", "left", "right", "top", "bottom"), "other views of the object"),
    "voice": "a voice sample", "map": "a map image", "marked": "a marked image", "dissolve": "a second image",
}
_STYLE_ONLY = re.compile(r"(?<!/)\bstyle references?\b", re.I)  # not "subject/style reference images"
# Which of several plain inputs is the one to start from.
_FIRST = {"start", "first", "front", "input", "source"}
_NOUN = {"image": "an image", "video": "a video", "audio": "an audio file"}


@dataclass(frozen=True)
class ToolRequest:
    """How a media tool runs a fal model: which inputs it fills itself."""
    # The input that takes the source file, and whether it is a list of them
    # (None: a text operation, which has none).
    media: str | None = None
    many: bool = False
    # Every input the tool fills, ``media`` included; the prompt aside.
    sends: tuple[str, ...] = ()

    def files(self, given: list):
        return given if self.many else given[0]


def _words(name: str) -> set[str]:
    return set(name.lower().split("_"))


def _property(schema, name: str) -> dict:
    prop = ((schema.input_schema or {}).get("properties") or {}).get(name)
    return prop if isinstance(prop, dict) else {}


def _file_input(name: str) -> bool:
    """A field that takes a file (an image, video or audio URL)."""
    return name.endswith("_url") or name.endswith("_urls")


def _media_of(schema, field) -> str | None:
    """The kind of file ``field`` takes by address, alone or in a list."""
    from app.services.fal_schema import SAMPLE_MEDIA

    words = _words(field.name)
    if field.type == "array":
        # A list of addresses, not of labels, sizes or objects that hold one.
        if not words & {"urls", "images", "videos", "audios", "photos", "frames"} or not fits_input(schema, field.name, [SAMPLE_MEDIA], count=False):
            return None
    elif not field.is_file and not _file_input(field.name) or "id" in words:
        return None
    return next((media for media, names in _MEDIA_WORDS.items() if words & names), None)


def _plain(op: Operation, schema) -> list:
    """The inputs that take ``op``'s source media, those for another file aside."""
    media = _SOURCES[op.id][0]
    return [f for f in schema.fields if _media_of(schema, f) == media and not _words(f.name) & _OTHER_FILE.keys()
            and not _STYLE_ONLY.search(f.description)]


def takes_no_source(op: Operation, schema) -> bool:
    """A text model, given to a tool that works on a file."""
    return not _plain(op, schema)


def tool_request(op: Operation, schema, sources: int = 1) -> ToolRequest | str:
    """How ``op``'s tool runs the fal model of ``schema`` with that many source
    files, or why it cannot tell where they go.

    Decided from the declared inputs alone, never from the model's ID: the one
    input of the source's kind the model requires; else the one for a reference
    (a first frame beside it is an extra); else the usual field; else
    the only one there is; else the one named as the start. An input for
    another file (a mask, a last frame, a style) is never taken for it. The
    Node tools put the files where this says and decide nothing
    (tools/tests/fixtures/generation-tool-requests.json pins both sides).
    """
    if op.id not in _SOURCES:
        return ToolRequest()
    media, usual = _SOURCES[op.id]
    plain = _plain(op, schema)
    required = [f for f in plain if f.name in _required(schema)]
    if sources > 1 and plain and (not any(f.type == "array" for f in plain) or any(f.type != "array" for f in required)):
        return f"This model takes one source {media}; {sources} were given."
    choice = [f for f in required or plain if sources == 1 or f.type == "array"]
    names = {f.name: f for f in choice}
    references = [f for f in choice if not required and "reference" in _words(f.name)]
    found = ((references[0] if len(references) == 1 else None)
             or next((names[n] for n in usual if n in names), None)
             or (choice[0] if len(choice) == 1 else None)
             or (first[0] if len(first := [f for f in choice if _words(f.name) & _FIRST]) == 1 else None))
    if found is None:
        return f"This model does not say which of its inputs takes the source {media}." if choice else f"This model takes no source {media}."
    filled = [n for n in ("aspect_ratio", "duration") if op.id == "image-to-video" and any(f.name == n for f in schema.fields)]
    return ToolRequest(found.name, found.type == "array", (found.name, *filled))


def twin(op: Operation, model: str) -> str | None:
    """The version of a text model that works on a file, for a tool that was
    given the text model: used only if fal has it, and shown as the model that runs."""
    if op.id == "edit-image" or op.id == "reference-to-image":
        return None if model.endswith("/edit") else f"{model}/edit"
    text = {"image-to-video": "text-to-video", "image-to-3d": "text-to-3d"}.get(op.id)
    return model.replace(text, op.id) if text and text in model else None


def _required(schema) -> set:
    if schema.input_schema is not None:
        return set(schema.input_schema.get("required") or ())
    return {f.name for f in schema.fields if f.required}


def fits_input(schema, name: str, value, *, count: bool = True) -> bool:
    """Whether ``value`` satisfies that input's own declaration (``count``
    False: whatever number of items a list needs)."""
    prop = _property(schema, name)
    if prop:
        from jsonschema import Draft7Validator
        if not count:
            prop = {k: v for k, v in prop.items() if k not in ("minItems", "maxItems")}
        try:
            Draft7Validator({"type": "object", "properties": {name: prop},
                             "definitions": schema.input_schema.get("definitions", {}),
                             "components": schema.input_schema.get("components", {})}).validate({name: value})
        except Exception:  # noqa: BLE001 - any schema mismatch means it does not fit
            return False
        return True
    field = next((f for f in schema.fields if f.name == name), None)
    return field is None or (field.type == "array") == isinstance(value, list)


def fitted_seconds(schema, name: str, seconds: int):
    """A length in the form the model declares it (5, "5", "5s"): the next one
    it offers, or its longest. None when no form fits."""
    field = next(f for f in schema.fields if f.name == name)
    offered = sorted((float(m[1]), i) for i, item in enumerate(field.enum or ()) if (m := re.fullmatch(r"(\d+(?:\.\d+)?)s?", str(item))))
    if offered:
        return field.enum[next((i for size, i in offered if size >= seconds), offered[-1][1])]
    return next((value for value in (seconds, str(seconds), f"{seconds}s") if fits_input(schema, name, value)), None)


def _card_takes(schema, name: str) -> bool:
    """Whether the choice card has a proper field for this input: a choice, a
    number or a text. A file, a list or an object takes a tool of its own. Only
    the type decides: the value typed is checked when it is quoted."""
    field = next((f for f in schema.fields if f.name == name), None)
    if field is None or field.is_file or _file_input(name):
        return False
    return bool(field.enum) or field.type in ("integer", "number", "string")


def _in_words(schema, name: str) -> str:
    """A missing input for a person, with the name a model needs to fill it."""
    field = next((f for f in schema.fields if f.name == name), None)
    kind = _media_of(schema, field) if field else None
    known = next((text for word, text in _OTHER_FILE.items() if word in _words(name)), None) if kind or _file_input(name) else None
    noun = known or _NOUN.get(kind)
    return f"{noun} ({name})" if noun else name


def input_problem(op: Operation, schema, options: dict | None = None, *, on_card: bool = False, sources: int = 1) -> str | None:
    """Why a fal model's declared inputs do not fit ``op``'s tool, or None.
    ``on_card``: before a pick, so an input the card asks for is no problem.

    ``schema`` is the model's ``ModelSchema``; ``options`` the pick's saved
    options, if any; ``sources`` how many files the call gives. The source
    needs an input that takes it (``tool_request``), and every other required
    input needs the tool, a default or a saved option to fill it. A required
    file only ever comes from the tool's own call, never a saved option.
    """
    from app.services.fal_schema import SAMPLE_MEDIA

    tool = op.tools[0] if op.tools else "this tool"
    names = {f.name: f for f in schema.fields}
    route = tool_request(op, schema, sources)
    if isinstance(route, str) and "takes no" not in route:
        return f"{route} {_ELSEWHERE}"
    if op.native and not schema.primary_text_field:
        return f"This model takes no text, and {tool} always sends the prompt. {_ELSEWHERE}"
    saved = {k for k in (options or {}) if not _file_input(k)}
    missing = sorted(name for name in _required(schema)
                     if name not in getattr(route, "sends", ()) and name != schema.primary_text_field
                     and (_file_input(name) or getattr(names.get(name), "is_file", False)
                          or (name not in saved and (name not in names or names[name].default is None)))
                     and not (on_card and _card_takes(schema, name)))
    if missing:
        wanted = list(dict.fromkeys(_in_words(schema, name) for name in missing))
        listed = " and ".join(filter(None, (", ".join(wanted[:-1]), wanted[-1])))
        return f"This model {'also ' if getattr(route, 'media', None) else ''}needs {listed}, which {tool} does not send. {_ELSEWHERE}"
    if isinstance(route, str):
        return f"{route} {_ELSEWHERE}"
    if route.media and not fits_input(schema, route.media, route.files([SAMPLE_MEDIA] * sources)):
        prop, media = _property(schema, route.media), _SOURCES[op.id][0]
        if route.many and sources < (least := prop.get("minItems") or 0):
            return f"This model needs at least {least} {media}s ({route.media}), and {sources} {'was' if sources == 1 else 'were'} given. {_ELSEWHERE}"
        if route.many and sources > (most := prop.get("maxItems") or sources):
            return f"This model takes at most {most} {media}s ({route.media}), and {sources} were given."
        return f"This model's {route.media} does not take a plain {media}. {_ELSEWHERE}"
    return None


# For the person who reads the reason and for the model that acts on it.
_ELSEWHERE = "Ask for it in a chat to run it with runFalModel."


def sample_input(op: Operation, model: str, schema: dict | None) -> dict:
    """A stand-in for the file ``op``'s tool supplies to ``model``, to price a
    pick before there is a call. Empty when the tool sends no file."""
    from app.services.fal_schema import SAMPLE_MEDIA

    parsed = _parsed(schema)
    route = tool_request(op, parsed) if parsed else None
    return {route.media: route.files([SAMPLE_MEDIA])} if getattr(route, "media", None) else {}


def _parsed(schema: dict | None):
    """A candidate's serialised schema as a ``ModelSchema`` (None: no schema to check)."""
    if not isinstance(schema, dict) or not schema.get("fields"):
        return None
    from app.services.fal_schema import ModelSchema, ParamField
    try:
        return ModelSchema(schema.get("endpoint_id") or "", fields=[ParamField(**f) for f in schema["fields"]],
                           primary_text_field=schema.get("primary_text_field"),
                           input_schema=schema.get("input_schema"))
    except (TypeError, ValueError):
        return None


def schema_problem(op: Operation, schema: dict | None, options: dict | None = None, *, on_card: bool = False) -> str | None:
    """``input_problem`` for a candidate's serialised schema (None: no schema to check)."""
    parsed = _parsed(schema)
    return None if parsed is None else input_problem(op, parsed, options, on_card=on_card)


def card_asks(op: Operation, schema: dict | None) -> list[str]:
    """The inputs the card must ask for before ``op``'s tool can run this model."""
    parsed = _parsed(schema)
    if parsed is None or input_problem(op, parsed) is None:
        return []
    return [name for name in missing_inputs(schema, {}) if name not in getattr(tool_request(op, parsed), "sends", ())]


def missing_inputs(schema: dict | None, options: dict | None) -> list[str]:
    """Required inputs that neither ``options`` nor a default fills (the prompt
    aside): a run of these options works only if its call supplies them."""
    parsed = _parsed(schema)
    if parsed is None:
        return []
    names = {f.name: f for f in parsed.fields}
    return sorted(name for name in _required(parsed)
                  if name != parsed.primary_text_field and name not in (options or {})
                  and (name not in names or names[name].default is None))
