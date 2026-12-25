"""
fal.ai Model Schema Service

Fetches and normalizes the OpenAPI 3.0 *input* schema for any fal.ai model
endpoint, so the UI can render model-specific parameter controls dynamically
(instead of hardcoding per-model payload shapes).

This is the foundation for the schema-driven "pick any fal model" system:

    GET https://api.fal.ai/v1/models?endpoint_id=<id>&expand=openapi-3.0

returns an OpenAPI 3.0 document for the model. We resolve the submit
endpoint's request-body schema, flatten it into a list of normalized
parameter fields, and tag the "primary" text/prompt field plus any
file/url inputs (reference image, source audio, etc.).

Schemas come from the fal catalog file (``fal_catalog``): only a model whose
details are not in it yet, or changed at fal, is read over the network, and is
then saved there. Parsed schemas are kept in memory.
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field, asdict
from decimal import Decimal, ROUND_CEILING
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

FAL_MODELS_API = "https://api.fal.ai/v1/models"
DEFAULT_SCHEMA_TTL = 24 * 3600  # schemas change rarely; cache for a day

# fal's documented ImageSize presets (not arbitrary model resolution labels):
# https://fal.ai/learn/tools/how-to-use-gpt-image-2
_IMAGE_SIZE_PRESETS = {
    "square_hd": (1024, 1024),
    "square": (512, 512),
    "portrait_4_3": (768, 1024),
    "portrait_16_9": (576, 1024),
    "landscape_4_3": (1024, 768),
    "landscape_16_9": (1024, 576),
}

# Candidate names for the model's primary text/prompt input, in priority order.
_PRIMARY_TEXT_FIELDS = (
    "prompt",
    "text",
    "gen_text",
    "script",
    "input_text",
    "text_input",
    "input",
    "query",
    "instruction",
    "motion_prompt",
    "text_prompt",
    "scene_description",
    "additional_prompt",
)


class FalRequestFailed(Exception):
    """fal could not be read. The message is short and holds no key;
    ``retry_after`` is how long fal asked callers to wait, in seconds."""

    def __init__(self, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = retry_after


def retry_after(response) -> float:
    try:
        return min(max(float(response.headers.get("retry-after", "")), 0.0), 120.0)
    except (AttributeError, ValueError):
        return 0.0


class PricingUnknown(ValueError):
    """Why a declared fal rate could not become a bounded price.

    ``reason`` is machine-readable (see ``app.services.fal_pricing.REASONS``);
    the message is a short sentence safe to show the owner and the agent.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


# Units fal bills by what the run consumed, which no declared option bounds.
_USAGE_UNITS = ("unit", "units", "credit", "credits", "compute second", "compute seconds", "")
# Units counted on the caller's input media, unknown until the media is read.
_INPUT_UNITS = re.compile(r"(?:\d+ )?(?:frames?|input seconds?|processed seconds?)")
# Short side in pixels for the resolution labels fal video models declare.
_FOLLOWS_INPUT = re.compile(r"\bmatch(?:es|ing)?\b[^.]{0,30}\b(?:input|source)\b")
_RESOLUTION_LINES = re.compile(r"(\d{3,4})p")
# A duration's unit, only where the text states the field's own unit:
# a range of its values ("4 to 30 seconds", "4-30s", "(0.5-22)s"), or a
# sentence whose subject is the field ("Clip length (seconds)", "Duration of
# the video in seconds", "How long the audio is, in seconds", "Number of
# seconds ...", "Seconds of video"). Sentences about how long the work takes
# are dropped first (``_value_sentences``), so no form or range ever reads them.
_DURATION_WORDS = r"milliseconds?|ms|seconds?|secs?|minutes?|mins?|hours?|hrs?|s"
_RANGE = re.compile(
    rf"(?<![\d.])(\d+(?:\.\d+)?)\s*({_DURATION_WORDS})?\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*\)?\s*({_DURATION_WORDS})\b", re.I)
_SUBJECT = r"(?:[\w'-]+\s+){0,4}?(?:duration|length)"
_SUBJECT_UNIT = [
    re.compile(rf"^{_SUBJECT}\s*\(\s*(?:in\s+)?({_DURATION_WORDS})\s*\)", re.I),
    re.compile(rf"^(?:{_SUBJECT}\b|how\s+long\b)[^.;!?]{{0,60}}?\bin\s+(?:whole\s+)?({_DURATION_WORDS})\b", re.I),
    re.compile(rf"^(?:the\s+)?(?:number\s+of\s+({_DURATION_WORDS})\b|({_DURATION_WORDS})\s+(?:of|for)\b)", re.I),
    # The noun and its unit side by side: "... audio length in seconds".
    re.compile(rf"\b(?:duration|length)\s+in\s+(?:whole\s+)?({_DURATION_WORDS})\b", re.I),
]
# A sentence with any of these is about how long the work takes, not the value.
_WORK_TIME = re.compile(r"\b(?:render\w*|process\w*|complet\w*|finish\w*|takes?|took|taking|wait\w*|retr(?:y|ies|ied|ying)"
                        r"|time\s*outs?|timeouts?|queue\w*|latency|runtime)\b", re.I)


def _value_sentences(text: str | None) -> list[str]:
    """The sentences of ``text`` that are not about work time."""
    return [s for s in re.split(r"(?<=[.;!?])\s+", (text or "").strip()) if s and not _WORK_TIME.search(s)]


def _unit_of(word: str) -> str:
    word = word.casefold()
    if word == "ms" or word.startswith("mil"):
        return "ms"
    return "h" if word.startswith("h") else "min" if word.startswith("m") else "s"


# The widest aspect ratio any fal video model declares; used when the model
# chooses ("auto") and declares no list to bound it.
_WIDEST_RATIO = Decimal(21) / Decimal(9)
# fal's own token formula for ByteDance video (tokens = width * height *
# seconds * 24 / 1024) is documented as "roughly", and its listed per-token
# rate holds for 480p/720p while 1080p costs about 9% more per token. This
# margin keeps every documented per-second figure covered (480p, 720p, 1080p).
_TOKEN_MARGIN = Decimal("1.15")
_TOKEN_MAX_LINES = 1080


_LENGTH_FIELDS = ("duration", "duration_seconds", "duration_sec", "duration_minutes", "seconds", "music_duration",
                  "duration_ms", "music_length_ms")
# Stands in for a file in a request that is only priced, never run.
SAMPLE_MEDIA = "https://example.invalid/input"


# What an input takes, from how it is declared (``takes_file``, ``file_kind``).
_MEDIA_WORDS = {
    "image": {"image", "images", "img", "photo", "photos", "picture", "pictures", "frame", "frames", "keyframe", "keyframes"},
    "video": {"video", "videos"},
    "audio": {"audio", "audios", "voice", "song", "speech", "sound"},
}
_ANY_MEDIA = set().union(*_MEDIA_WORDS.values())
_MASK_WORDS = {"mask", "masks"}
# A name that ends in one of these names the file itself; "voice" may be a
# preset and "source" a word, so those need the description to say so.
_FILE_NOUNS = (_ANY_MEDIA - {"voice", "song", "speech", "sound"}) | _MASK_WORDS | {
    "file", "files", "mesh", "meshes"}
# A name that ends in one of these is about a file: a text, a label, an ID, a setting.
_ABOUT_A_FILE = {word + end for end in ("", "s") for word in (
    "description", "prompt", "caption", "text", "label", "name", "id", "title", "size", "type", "format", "style", "mode",
    "quality", "strength", "scale", "weight", "count", "number", "ratio", "index", "language", "duration", "resolution",
    "position", "location", "subfolder", "instruction", "setting")}
_SAYS_ADDRESS = re.compile(r"\b(?:ur[li]s?|base64)\b", re.I)
# "A language code, or a reference audio URL" is no plain file input: it opens so.
_IS_ADDRESS = re.compile(r"\W*(?:(?:an?|the|optional|public|https?)\s+)*(?:ur[li]s?|base64)\b", re.I)
_SAYS_TEXT = re.compile(r"\W*(?:(?:an?|the|optional|short|brief|detailed)\s+)*(?:text\w*|description|prompt|caption|name|label|id)\b", re.I)
_SAYS_KIND = re.compile(r"\bur[li]s? (?:of|to|for) (?:(?:an?|the|your|input|source|original|reference|main)\s+)*(image|photo|video|audio)", re.I)


# A name's words, however it joins them: image_url, imageUrl, image-url, imageURLs2.
_NAME_WORD = re.compile(r"[A-Z]+s(?![a-z])|[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def spelled(name: str) -> str:
    """``name`` in snake case. Every rule here and in ``generation_operations``
    that reads an input's name reads it so, and so does fal-generic.ts."""
    return "_".join(_NAME_WORD.findall(name)).lower()


def name_words(name: str) -> list[str]:
    words = spelled(name).split("_")
    while len(words) > 1 and words[-1].isdigit():  # image_url_2
        words.pop()
    return words


def _names_an_address(words: list[str]) -> bool:
    return words[-1].endswith(("url", "urls", "uri", "uris"))


def _name_or_path(words: list[str]) -> bool:
    """An input that also takes a name ("owner/repo", "v2", "canny")."""
    return words[-1] in ("path", "paths", "checkpoint") or words[-3:] == ["control", "method", "url"]


def takes_file(name: str, description: str = "", fmt: str | None = None) -> bool:
    """Whether an input that takes text takes the address of a file, not words
    about one. The one rule for the router, the choice card, the file guard and
    the price; ``ModelSchema.files`` applies it to a model's inputs."""
    if fmt == "uri":
        return True
    words = name_words(name)
    if _name_or_path(words):  # the path of a model or its weights is no file here
        return bool(_IS_ADDRESS.match(description)) and not _ANY_MEDIA.isdisjoint(words[-2:-1])
    if _names_an_address(words):
        return True
    if words[-1] in _ABOUT_A_FILE:
        return False
    if words[-1] in _FILE_NOUNS or words[-2:] == ["image", "source"]:
        return bool(_SAYS_ADDRESS.search(description)) or not _SAYS_TEXT.match(description)
    return bool(_IS_ADDRESS.match(description)) and not _ANY_MEDIA.isdisjoint(words)


def file_kind(name: str, description: str = "") -> str | None:
    """What a file input takes, by its name or else its description: image (a
    mask is one), video or audio. None: another file, or it does not say."""
    words = set(name_words(name))
    kind = next((kind for kind, names in _MEDIA_WORDS.items() if words & names), None)
    if kind or words & _MASK_WORDS:
        return kind or "image"
    said = _SAYS_KIND.search(description)
    return said and said[1].lower().replace("photo", "image")


# Which option values name a local file. ``is_file`` is what the model declares
# of a top-level input (``ModelSchema.files``, which also goes to the executor):
# a declared file is one whatever its name. Inside a list of objects, or for a
# model that declares nothing, only the name tells. tools/providers/fal-generic.ts
# reads local files by this same rule: change both together, or a chat could read
# files outside its uploads and a price request could carry a path.
# tools/tests/fixtures/local-file-rule.json holds both to the same answers.
_EXPLICIT_PATH = re.compile(r"file:|[/\\~]|\.\.?[/\\]|[a-z]:[/\\]", re.I)
_REMOTE_VALUE = re.compile(r"data:|(?!file:)[a-z][a-z0-9+.-]+://", re.I | re.A)


def names_local_file(key: str, value: str, is_file: bool | None = None) -> bool:
    if not value or _REMOTE_VALUE.match(value):
        return False
    if is_file:
        return True
    words = name_words(key)
    if _name_or_path(words):
        return bool(_EXPLICIT_PATH.match(value))
    return is_file is None and (_names_an_address(words) or words[-1] in _FILE_NOUNS or words[-2:] == ["image", "source"])


def _size_of(value) -> Decimal | None:
    """A declared length or resolution as a comparable number ("10s", "1080p", "4K")."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|sec|seconds?|p|k)?", str(value).strip().casefold())
    if not match:
        return None
    # "4K" is 2160 lines, beside labels such as "1080p".
    return Decimal(match[1]) * (540 if match[2] == "k" else 1)


def _nested_text(value, inside: bool = False) -> str:
    """Every string within the lists and objects of ``value``."""
    if isinstance(value, str):
        return value if inside else ""
    if isinstance(value, dict):
        return "".join(_nested_text(v, inside or isinstance(v, (dict, list))) for v in value.values())
    return "".join(_nested_text(v, True) for v in value) if isinstance(value, list) else ""


def _file_as_text(error) -> bool:
    """fal takes a file object's URL alone where the schema declares the object."""
    return (error.validator == "type" and isinstance(error.instance, str) and bool(error.instance)
            and isinstance(error.schema, dict) and "url" in (error.schema.get("properties") or {}))


def _rule(errors: list) -> str:
    """The first thing to fix: the field and its rule, never a value given."""
    from jsonschema.exceptions import best_match

    def missing(error):
        return [n for n in error.validator_value if n not in error.instance]

    error = min(errors, key=lambda e: (e.validator != "required", len(e.absolute_path)))
    while error.validator in ("anyOf", "oneOf", "allOf") and error.context:
        branches = [e for e in error.context if not (e.validator == "type" and e.validator_value == "null")]
        if len(branches) > 1 and all(e.validator == "required" and not e.path for e in branches):
            names = dict.fromkeys(n for e in branches for n in missing(e))
            return f"it needs one of {', '.join(names)}"
        if len({e.schema_path[0] for e in branches}) != 1:
            break
        error = best_match(branches)
    where = ".".join(str(part) for part in error.absolute_path)
    rule, bound = error.validator, error.validator_value
    if rule == "required":
        return f"missing {', '.join(f'{where}.{n}' if where else n for n in missing(error))}"
    text = {
        "enum": lambda: "must be one of " + ", ".join(map(str, bound[:20])) + (", ..." if len(bound) > 20 else ""),
        "const": lambda: f"must be {bound}",
        "type": lambda: "must be " + " or ".join(bound if isinstance(bound, list) else [bound]),
        "minimum": lambda: f"must be at least {bound}", "maximum": lambda: f"must be at most {bound}",
        "exclusiveMinimum": lambda: f"must be more than {bound}", "exclusiveMaximum": lambda: f"must be less than {bound}",
        "multipleOf": lambda: f"must be a multiple of {bound}",
        "minLength": lambda: f"needs at least {bound} characters", "maxLength": lambda: f"takes at most {bound} characters",
        "minItems": lambda: f"needs at least {bound} item(s)", "maxItems": lambda: f"takes at most {bound} item(s)",
        "pattern": lambda: f"must match the pattern {bound}",
        "additionalProperties": lambda: "has a setting that is not declared",
    }.get(rule, lambda: "is not in a form the model accepts")()
    return f"{where or 'the request'} {text}"[:400]


@dataclass
class ParamField:
    """A single normalized input parameter for a model."""

    name: str
    type: str = "string"  # string | integer | number | boolean | enum | array | object | file
    title: str = ""
    description: str = ""
    required: bool = False
    default: Any = None
    enum: Optional[list] = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    format: Optional[str] = None
    is_file: bool = False
    is_primary_text: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ModelSchema:
    """Normalized input schema for a fal.ai model endpoint."""

    endpoint_id: str
    fields: list[ParamField] = field(default_factory=list)
    primary_text_field: Optional[str] = None
    input_schema: Optional[dict] = None

    def validate_options(self, options: dict, prompt: str, *, partial: bool = False) -> dict:
        """Validate tool input against the same declared fields the picker uses.

        Undeclared parameters are refused, not silently dropped. Defaults and
        the primary text field are resolved once, before pricing and execution.
        ``partial`` checks only named saved settings, never request completeness.
        """
        import math

        fields = {f.name: f for f in self.fields}
        # A pass-through model declares no fields and takes any.
        if fields and (undeclared := sorted(map(str, set(options) - fields.keys()))):
            raise ValueError(f"Unknown model option: {', '.join(undeclared[:5])[:200]}. Use the model's declared parameters.")
        values = {} if partial else {f.name: f.default for f in self.fields if f.default is not None}
        values.update(options)
        if self.primary_text_field in options:
            raise ValueError("Pass the prompt separately, not in options.")
        if not partial and prompt:
            if not self.primary_text_field:
                raise ValueError("This model has no declared text input.")
            values[self.primary_text_field] = prompt
        elif not partial and self.primary_text_field:
            # Never a made-up prompt: left out where the model does not need one.
            values.pop(self.primary_text_field, None)
            if self.needs_prompt:
                raise ValueError(f"This model needs a text prompt ({self.primary_text_field}).")
        if self.input_schema is not None:
            # Keep nested object/array constraints and local references from
            # the provider's OpenAPI document. Never resolve external URLs.
            from jsonschema import Draft7Validator
            def local_refs(value):
                if isinstance(value, dict):
                    if "$ref" in value and not str(value["$ref"]).startswith("#/"):
                        raise ValueError("External model schema references are not supported.")
                    for item in value.values():
                        local_refs(item)
                elif isinstance(value, list):
                    for item in value:
                        local_refs(item)
            local_refs(self.input_schema)
            schema = self.input_schema
            if partial:
                # Only property values are saved, not a complete request. Keep
                # reference targets and nested constraints, but omit root-level
                # requirements/combinations involving other per-call inputs.
                schema = {key: schema[key] for key in ("properties", "definitions", "$defs", "components")
                          if key in schema}
            try:
                errors = [e for e in Draft7Validator(schema).iter_errors(values) if not _file_as_text(e)]
            except Exception:  # a schema the validator cannot read
                raise ValueError("Model options do not match the declared input schema.") from None
            if errors:
                # jsonschema's own text includes the user's values: name only
                # the field and its rule in a tool error or application log.
                raise ValueError(f"Model options do not match the declared input schema: {_rule(errors)}.") from None
            return values
        for name, f in fields.items():
            if name not in values:
                if f.required and not partial:
                    raise ValueError(f"Missing required model option: {name}.")
                continue
            value = values[name]
            valid = True
            if f.enum is not None:
                valid = any(type(value) is type(item) and value == item for item in f.enum)
            elif f.type in ("string", "file"):
                valid = isinstance(value, str)
            elif f.type == "integer":
                valid = type(value) is int
            elif f.type == "number":
                valid = type(value) in (int, float) and math.isfinite(value)
            elif f.type == "boolean":
                valid = type(value) is bool
            elif f.type == "array":
                valid = isinstance(value, list)
            if valid and type(value) in (int, float):
                valid = (math.isfinite(value) and (f.minimum is None or value >= f.minimum)
                         and (f.maximum is None or value <= f.maximum))
            if not valid:
                raise ValueError(f"Invalid model option: {name}" + (f" must be one of {', '.join(map(str, f.enum[:20]))}." if f.enum else "."))
        return values

    def files(self) -> dict[str, str | None] | None:
        """The inputs that take a file, or a list of them, with its kind
        (``file_kind``). None for a model that declares no inputs."""
        if not self.fields:
            return None
        return {f.name: file_kind(f.name, f.description) for f in self.fields
                if f.is_file or f.type not in ("boolean", "integer", "number") and not f.enum
                and takes_file(f.name, f.description, f.format)}

    @property
    def needs_prompt(self) -> bool:
        """Whether a request must carry text in the primary field."""
        return any(f.is_primary_text and f.required for f in self.fields)

    def defaults(self) -> dict:
        """The declared defaults of everything but the prompt."""
        return {f.name: f.default for f in self.fields if not f.is_primary_text and f.default is not None}

    def sample_options(self, media: str = "") -> dict:
        """The defaults plus a stand-in for each file the model must be given
        (a price needs a complete request; the files themselves come with the
        real call). ``media``: also fill the main input of that kind when it
        is optional, as fal still refuses an edit without its image."""
        values = self.defaults()
        files = self.files() or {}
        main = next((f.name for n in (f"{media}_urls", f"{media}_url") for f in self.fields if spelled(f.name) == n), None) if media else None
        for f in self.fields:
            if f.is_primary_text or f.name in values and f.name != main:
                continue
            if f.name == main or (f.required and f.name in files):
                values[f.name] = [SAMPLE_MEDIA] if f.type == "array" else SAMPLE_MEDIA
            elif f.required:
                declared = ((self.input_schema or {}).get("properties") or {}).get(f.name) or {}
                examples = declared.get("examples")
                if isinstance(examples, list) and examples:
                    values[f.name] = examples[0]
                elif f.enum:
                    values[f.name] = f.enum[0]
        return values

    def largest_options(self, options: dict, notes: list) -> dict | None:
        """``options`` with every length or resolution the model would pick
        itself (unset or "auto") set to the largest it declares; None when
        there is none to set. A length that follows the input stays unset."""
        values = dict(options)
        for f in self.fields:
            if f.name not in (*_LENGTH_FIELDS, "num_frames", "resolution"):
                continue
            if values.get(f.name) not in (None, "", "auto", "adaptive", "default", 0, "0"):
                continue
            if _FOLLOWS_INPUT.search(" ".join((f.name, f.title, f.description)).lower()):
                continue
            sized = [(size, item) for item in f.enum or [] if (size := _size_of(item))]
            if sized:
                top = max(sized, key=lambda pair: pair[0])[1]
            elif f.name == "resolution" or (bound := self._bound(f, None)[0]) is None:
                continue
            else:
                top = int(bound) if bound == bound.to_integral_value() else float(bound)
                top = str(top) if f.type == "string" else top
            values[f.name] = top
            notes.append(f"{f.name.replace('_', ' ')} up to {top} (the model picks it)")
        return values if values != options else None

    def pricing_quantity(self, unit: str, options: dict, prompt: str | None = None, notes: list | None = None):
        """Conservative billable units from this model's declared parameters.

        fal's documented ImageSize presets have fixed pixel dimensions. For an
        unresolved size, only a fully understood enum can bound the largest
        allowed output; arbitrary resolution labels are not guessed. A duration
        the model picks itself ("auto" or unset) is bounded by the largest value
        it declares. Whole billing units round up so a fractional block cannot
        under-reserve the cap. ``notes`` collects each assumption for display.
        Raises :class:`PricingUnknown` (a ValueError) with a reason otherwise.
        """
        notes = notes if notes is not None else []
        fields = {f.name: f for f in self.fields}

        def number(value):
            if type(value) not in (int, float, str):
                raise PricingUnknown("invalid_options", "Unknown billable quantity.")
            try:
                value = Decimal(str(value))
            except ArithmeticError:
                raise PricingUnknown("invalid_options", "Unknown billable quantity.") from None
            if not value.is_finite() or value <= 0:
                raise PricingUnknown("invalid_options", "Unknown billable quantity.")
            return value

        count_fields = [name for name in ("num_images", "number_of_images", "num_outputs", "num_videos", "num_samples", "batch_size")
                        if name in fields and name in options]
        if len(count_fields) > 1:
            raise PricingUnknown("invalid_options", "Ambiguous output count.")
        count = number(options[count_fields[0]]) if count_fields else Decimal(1)
        if count != count.to_integral_value() or count > 100:
            raise PricingUnknown("invalid_options", "Invalid output count.")
        unit = re.sub(r"\s+", " ", unit.strip().casefold())
        if unit.startswith("per "):
            unit = unit[4:]
        unit = {"requests": "request", "inferences": "inference", "images": "image",
                "videos": "video", "audios": "audio", "meshes": "mesh",
                "generations": "generation", "characters": "character",
                "seconds": "second", "minutes": "minute", "megapixels": "megapixel",
                "processed megapixels": "processed megapixel", "cloned voices": "cloned voice"}.get(unit, unit)
        if unit in ("request", "inference"):
            return Decimal(1), Decimal(1)
        if unit in ("image", "video", "audio", "mesh", "3d", "generation", "cloned voice"):
            return Decimal(1), count
        if unit in _USAGE_UNITS:
            raise PricingUnknown("billed_by_usage", "fal bills this model by what each run uses, which is not known in advance.")
        if _INPUT_UNITS.fullmatch(unit):
            raise PricingUnknown("depends_on_input", "The cost depends on the length of the input media.")
        if unit in ("character", "characters", "1k chars", "1000 characters", "1000 utf-8 bytes"):
            if not prompt:
                # The text may be in a list (dialogue turns): count all of it.
                prompt = _nested_text(options)
                if not prompt and not self.primary_text_field and not any(f.type in ("array", "object") for f in self.fields):
                    raise PricingUnknown("billed_by_usage", "Priced by the length of the text the model writes.")
            if not prompt:
                raise PricingUnknown("needs_prompt", "Priced by text length; the prompt is needed for a price.")
            divisor = 1 if unit == "character" else 1000
            length = len(prompt.encode("utf-8")) if unit == "1000 utf-8 bytes" else len(prompt)
            quantity = (Decimal(length) / divisor).to_integral_value(rounding=ROUND_CEILING)
            return quantity, count
        duration_unit = re.fullmatch(r"(?:(\d+) )?(seconds?|minutes?)", unit)
        if duration_unit:
            block_seconds = number(duration_unit[1] or 1) * (60 if duration_unit[2].startswith("minute") else 1)
            quantity = self._seconds(options, notes) / block_seconds
            return quantity.to_integral_value(rounding=ROUND_CEILING), count
        token_unit = re.fullmatch(r"(\d+)?\s*(k|m)?\s*tokens?", unit)
        if token_unit:
            per = Decimal(token_unit[1] or 1) * {"k": 1000, "m": 1_000_000, None: 1}[token_unit[2]]
            return self._video_tokens(options, notes) / per, count
        if unit in ("megapixel", "processed megapixel"):
            if unit == "processed megapixel" and self._has_media_input(options, "image"):
                # Input images are billed too, at sizes only the files declare.
                raise PricingUnknown("depends_on_input", "The cost includes the input images' size.")
            dimensions = options.get("image_size") if "image_size" in fields else None
            if isinstance(dimensions, str) and dimensions in _IMAGE_SIZE_PRESETS:
                width, height = _IMAGE_SIZE_PRESETS[dimensions]
                dimensions = {"width": width, "height": height}
            if dimensions is None and {"width", "height"} <= fields.keys():
                dimensions = options
            if not isinstance(dimensions, dict) and "image_size" in fields:
                allowed = fields["image_size"].enum
                if allowed and all(isinstance(size, str) and size in _IMAGE_SIZE_PRESETS for size in allowed):
                    width, height = max((_IMAGE_SIZE_PRESETS[size] for size in allowed), key=lambda size: size[0] * size[1])
                    dimensions = {"width": width, "height": height}
                    notes.append(f"largest size {width}×{height}")
            if not isinstance(dimensions, dict) or any(type(dimensions.get(k)) is not int for k in ("width", "height")):
                raise PricingUnknown("needs_option", "Priced per megapixel; choose a declared output size for a price.")
            quantity = number(dimensions["width"]) * number(dimensions["height"]) / 1_000_000
            return quantity.to_integral_value(rounding=ROUND_CEILING), count
        raise PricingUnknown("unsupported_unit", f"Pricing unit \"{unit}\" is not supported yet.")

    def _declared_max(self, field: "ParamField") -> Decimal | None:
        """The field's largest value from its structure: enum, maximum."""
        candidates = []
        for item in field.enum or []:
            try:
                candidates.append(Decimal(str(item).rstrip("s")))
            except ArithmeticError:
                continue
        raw = ((self.input_schema or {}).get("properties") or {}).get(field.name) or {}
        for variant in [raw, *(raw.get("anyOf") or []), *(raw.get("oneOf") or [])]:
            if isinstance(variant, dict) and isinstance(variant.get("maximum"), (int, float)):
                candidates.append(Decimal(str(variant["maximum"])))
        if field.maximum is not None:
            candidates.append(Decimal(str(field.maximum)))
        candidates = [c for c in candidates if c.is_finite() and c > 0]
        return max(candidates) if candidates else None

    @staticmethod
    def _prose_range(field: "ParamField"):
        """A range stated in prose: unit-bearing ("4 to 30s") or a bare
        parenthesised one ("Duration in seconds (0.5-30)")."""
        text = " ".join(_value_sentences(field.description))
        return _RANGE.search(text) or re.search(r"\((\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)\)", text)

    def _bound(self, field: "ParamField", value):
        """A declared number, or the field's own largest value when the model
        chooses (``auto``/unset). None when nothing declared bounds it."""
        if value not in (None, "", "auto", "adaptive", "default"):
            return value, False
        top = self._declared_max(field)
        if top is None and (span := self._prose_range(field)):
            top = Decimal(span[3] if span.re is _RANGE else span[2])
            top = top if top.is_finite() and top > 0 else None
        return top, True

    @staticmethod
    def _enum_suffix(field: "ParamField") -> str | None:
        """The unit every numeric enum value carries (``"5s"``, ``"10s"``)."""
        units = {m[1] for item in field.enum or []
                 if (m := re.fullmatch(r"[0-9]+(?:\.[0-9]+)?\s*(s|sec|seconds?|m|min|minutes?)", str(item)))}
        values = [i for i in field.enum or [] if str(i) not in ("auto", "adaptive", "default")]
        return units.pop() if len(units) == 1 and values and all(
            re.fullmatch(r"[0-9]+(?:\.[0-9]+)?\s*[a-z]+", str(i)) for i in values) else None

    def _value_units(self, field: "ParamField", name: str) -> set:
        """Units declared for this field's own value, from structure only:
        (a) the field's name; (b) a unit every enum value carries; (c) a range
        of values with its unit that is the field's bound or agrees with its
        declared maximum; (d) a sentence whose subject is the field and that
        names its unit (``_SUBJECT_UNIT``). Any other unit word is ignored."""
        units = set()
        if name in ("duration_seconds", "duration_sec", "seconds"):
            units.add("s")
        elif name == "duration_minutes":
            units.add("min")
        elif name.endswith("_ms"):
            units.add("ms")
        if suffix := self._enum_suffix(field):
            units.add(_unit_of(suffix))
        units.update(self._prose_units(field)[0])
        return units

    def _prose_units(self, field: "ParamField") -> tuple[set, list]:
        """Units the field's title/description declare (forms (c) and (d)
        above) and which form matched, for the catalog audit."""
        units, forms = set(), []
        top = self._declared_max(field)
        description = " ".join(_value_sentences(field.description))
        first = _RANGE.search(description)
        for m in _RANGE.finditer(description):
            # The range agrees with the declared maximum or, with none, is the
            # bound itself (the one ``_bound`` reads).
            if (Decimal(m[3]) == top) if top is not None else m.start() == first.start():
                units.update(_unit_of(u) for u in (m[2], m[4]) if u)
                forms.append(("range", m[0]))
        for sentence in _value_sentences(field.title) + _value_sentences(field.description):
            for index, form in enumerate(_SUBJECT_UNIT):
                if m := form.search(sentence):
                    units.add(_unit_of(next(g for g in reversed(m.groups()) if g)))
                    forms.append((("subject (unit)", "subject … in unit", "number of unit / unit of",
                                   "noun in unit")[index], m[0]))
        return units, forms

    def _seconds(self, options: dict, notes: list) -> Decimal:
        fields = {f.name: f for f in self.fields}
        durations = []
        for name in _LENGTH_FIELDS:
            if name not in fields:
                continue
            field = fields[name]
            declaration = " ".join((name, field.title, field.description)).lower()
            chosen = options.get(name)
            if chosen in (None, "", 0, "0") and _FOLLOWS_INPUT.search(declaration):
                raise PricingUnknown("depends_on_input", "Priced per second, and unless you set a length it follows the input media.")
            value, bounded = self._bound(field, chosen)
            if value is None:
                continue
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(s|sec|seconds?|m|min|minutes?)?", str(value))
            if not match:
                continue
            units = self._value_units(field, name)
            if match[2]:
                units.add(_unit_of(match[2]))
            # Exactly one unit, tied to this field's value; milliseconds only
            # where the model names the field so, never hours.
            scale = {"s": Decimal(1), "min": Decimal(60), "ms": Decimal("0.001")}
            if len(units) != 1 or (unit := units.pop()) not in scale or (unit == "ms" and not name.endswith("_ms")):
                continue
            seconds = Decimal(match[1]) * scale[unit]
            if not seconds.is_finite() or seconds <= 0:
                continue
            if bounded:
                notes.append(f"length up to {seconds.normalize():f} s (the model picks it)")
            durations.append(seconds)
        if not durations and (frames := self._frame_seconds(options, notes)) is not None:
            return frames
        if len(durations) != 1:
            if any(f.name in ("duration", "duration_seconds", "seconds") for f in self.fields):
                raise PricingUnknown("needs_option", "Priced per second, but the model does not declare its length in seconds.")
            if any((self.files() or {}).values()):
                raise PricingUnknown("depends_on_input", "Priced per second of output, and the length follows the input media.")
            raise PricingUnknown("length_not_declared", "Priced per second, and the model sets its own length without a declared limit.")
        return durations[0]

    def _frame_seconds(self, options: dict, notes: list) -> Decimal | None:
        """Length of a model declaring frames and a frame rate: frames / fps.
        The rate is the lower of the chosen and default fps, so a faster
        frame rate never prices below fal's per-second rate at the default."""
        fields = {f.name: f for f in self.fields}
        rate_name = next((n for n in ("frames_per_second", "fps", "frame_rate") if n in fields), None)
        if "num_frames" not in fields or rate_name is None:
            return None
        frames, bounded = self._bound(fields["num_frames"], options.get("num_frames"))
        rates = [options.get(rate_name), fields[rate_name].default]
        try:
            frames = Decimal(str(frames))
            fps = min(Decimal(str(r)) for r in rates if r not in (None, ""))
        except (ArithmeticError, ValueError):
            return None
        if not (frames.is_finite() and fps.is_finite() and frames > 0 and fps > 0):
            return None
        interpolated = options.get("num_interpolated_frames")
        if options.get("adjust_fps_for_interpolation") is False and isinstance(interpolated, int) and interpolated > 0:
            frames *= 1 + interpolated
        seconds = frames / fps
        notes.append(f"{frames.normalize():f} frames at {fps.normalize():f} fps"
                     + (" (the most the model allows)" if bounded else ""))
        return seconds

    def _has_media_input(self, options: dict, media: str) -> bool:
        files = self.files()
        if files is None:
            files = {name: file_kind(name) for name in options if takes_file(name)}

        def given(value, name, kind) -> bool:
            if isinstance(value, dict):
                return any(given(item, key, file_kind(key) or kind) for key, item in value.items())
            if isinstance(value, list):
                return any(given(item, name, kind) for item in value)
            return kind == media and isinstance(value, str) and bool(value) and (
                name in files or names_local_file(name, "/file"))
        return any(given(value, name, files.get(name)) for name, value in options.items())

    def _video_tokens(self, options: dict, notes: list) -> Decimal:
        """fal's documented ByteDance formula: width * height * seconds * 24 / 1024."""
        fields = {f.name: f for f in self.fields}
        if "resolution" not in fields or not any(n in fields for n in ("duration", "duration_seconds")):
            # The rate is plain; only how many tokens the run uses is unknown.
            raise PricingUnknown("billed_by_usage", "fal bills this model by the tokens each run uses, which are not known in advance.")
        resolution = options.get("resolution") or fields["resolution"].default
        label = str(resolution or "").strip().casefold()
        lines = _RESOLUTION_LINES.fullmatch(label)
        lines = Decimal(lines[1]) if lines else {"2k": Decimal(1440), "4k": Decimal(2160)}.get(label)
        # Whether the rate applies is settled before anything about the input.
        if lines is None or lines > _TOKEN_MAX_LINES:
            raise PricingUnknown("rate_not_listed", f"fal lists no token rate for {resolution}.")
        if self._has_media_input(options, "video") or str(options.get("task", "")).casefold() in ("editing", "extension"):
            raise PricingUnknown("depends_on_input", "Input video length is billed too and is not known in advance.")
        ratio = None
        aspect = options.get("aspect_ratio")
        parsed = re.fullmatch(r"(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)", str(aspect or ""))
        if parsed and Decimal(parsed[1]) > 0 and Decimal(parsed[2]) > 0:
            ratio = Decimal(parsed[1]) / Decimal(parsed[2])
        else:
            declared = []
            for item in (fields.get("aspect_ratio").enum or []) if "aspect_ratio" in fields else []:
                found = re.fullmatch(r"(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)", str(item))
                if found and Decimal(found[1]) > 0 and Decimal(found[2]) > 0:
                    declared.append(Decimal(found[1]) / Decimal(found[2]))
            ratio = max(declared, key=lambda r: max(r, 1 / r)) if declared else _WIDEST_RATIO
            notes.append("widest allowed shape (the model picks it)")
        long_side = (lines * max(ratio, 1 / ratio)).to_integral_value(rounding=ROUND_CEILING)
        seconds = self._seconds(options, notes)
        tokens = (lines * long_side * seconds * 24 / 1024 * _TOKEN_MARGIN).to_integral_value(rounding=ROUND_CEILING)
        notes.append(f"about {tokens:,} tokens for {seconds.normalize():f} s at {lines}p, with a 15% margin")
        return tokens

    def to_dict(self) -> dict:
        return {
            "endpoint_id": self.endpoint_id,
            "primary_text_field": self.primary_text_field,
            "fields": [f.to_dict() for f in self.fields],
            "input_schema": self.input_schema,
        }


def _resolve_ref(ref: str, root: dict) -> dict:
    """Resolve a local JSON-schema ``$ref`` (e.g. '#/components/schemas/Foo')."""
    if not ref.startswith("#/"):
        return {}
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
        if node is None:
            return {}
    return node if isinstance(node, dict) else {}


def _deref(schema: dict, root: dict, _depth: int = 0) -> dict:
    """Follow a ``$ref`` once and merge single-branch allOf, defensively bounded."""
    if not isinstance(schema, dict) or _depth > 5:
        return schema if isinstance(schema, dict) else {}
    if "$ref" in schema:
        resolved = _resolve_ref(schema["$ref"], root)
        # Preserve sibling keys (title/description/default) declared alongside $ref.
        merged = {**resolved, **{k: v for k, v in schema.items() if k != "$ref"}}
        return _deref(merged, root, _depth + 1)
    # fal frequently wraps enums as ``allOf: [{$ref: Enum}]``.
    all_of = schema.get("allOf")
    if isinstance(all_of, list) and len(all_of) == 1:
        merged = {**_deref(all_of[0], root, _depth + 1), **{k: v for k, v in schema.items() if k != "allOf"}}
        return merged
    return schema


def _find_input_schema(openapi: dict) -> Optional[dict]:
    """Locate the request-body input schema in a fal OpenAPI document.

    Strategy: scan POST paths for a JSON request body and use the first that
    resolves to a non-empty object schema. Falls back to a component schema
    whose name ends with "Input".
    """
    root = openapi

    # 1) Prefer a POST request body (the model's submit endpoint).
    paths = openapi.get("paths", {})
    if isinstance(paths, dict):
        for methods in paths.values():
            if not isinstance(methods, dict):
                continue
            post = methods.get("post")
            if not isinstance(post, dict):
                continue
            body = post.get("requestBody", {})
            content = body.get("content", {}) if isinstance(body, dict) else {}
            json_body = content.get("application/json", {}) if isinstance(content, dict) else {}
            raw = json_body.get("schema")
            if not raw:
                continue
            resolved = _deref(raw, root)
            # No declared properties: a pass-through body that takes anything.
            return resolved if resolved.get("properties") else {**resolved, "properties": {}}

    # 2) Fall back to a components schema named "...Input".
    schemas = openapi.get("components", {}).get("schemas", {})
    if isinstance(schemas, dict):
        for name, schema in schemas.items():
            if name.endswith("Input") and isinstance(schema, dict) and schema.get("properties"):
                return _deref(schema, root)
        # Last resort: the first object schema with properties.
        for name, schema in schemas.items():
            if name != "QueueStatus" and isinstance(schema, dict) and schema.get("properties"):
                return _deref(schema, root)

    return None


def _is_file_field(name: str, prop: dict) -> bool:
    """Whether this property takes one file, by its address."""
    # Media-related names also occur on switches (generate_audio), counts
    # and arrays. Only strings can be a single file/URL input, or a file
    # object, which fal takes as its URL alone too.
    if prop.get("type") == "object" and "url" in (prop.get("properties") or {}):
        return takes_file(name, prop.get("description") or "")
    if prop.get("type") not in (None, "string"):
        return False
    variants = [v for v in (prop.get("anyOf") or prop.get("oneOf") or []) if isinstance(v, dict)]
    if any("$ref" in v or v.get("enum") or v.get("type") not in (None, "string", "null") for v in variants):
        # A union such as image_size (preset name or {width, height}) is a
        # setting, not an upload.
        return False
    # Plain "audio"/"image" could be an enum (an output format), not a file.
    return not prop.get("enum") and takes_file(name, prop.get("description") or "", prop.get("format"))


def _choices(prop: dict) -> list:
    """The values a declaration offers; a constant is the only one."""
    if isinstance(prop.get("enum"), list) and prop["enum"]:
        return prop["enum"]
    return [prop["const"]] if prop.get("const") is not None and prop.get("type") != "boolean" else []


def _normalize_field(name: str, prop: dict, required: bool, root: dict) -> ParamField:
    prop = _deref(prop, root)
    variants = [_deref(v, root) for v in (prop.get("anyOf") or prop.get("oneOf") or []) if isinstance(v, dict)]
    concrete = [v for v in variants if v.get("type") != "null"]
    if len(concrete) == 1 and len(variants) == 2 and concrete[0].get("type") != "object":
        # An optional value ("number or null") keeps its real type, bounds and choices.
        prop = {**concrete[0], **{k: v for k, v in prop.items() if k not in ("anyOf", "oneOf")}}
    json_type = prop.get("type")
    enum = _choices(prop) or None
    if not enum and len(concrete) > 1 and all(map(_choices, concrete)):
        enum = [item for variant in concrete for item in _choices(variant)]

    if json_type == "boolean":
        ptype = "boolean"
    elif isinstance(enum, list) and enum:
        ptype = "enum"
    elif _is_file_field(name, prop):
        ptype = "file"
    elif json_type == "integer":
        ptype = "integer"
    elif json_type == "number":
        ptype = "number"
    elif json_type == "array":
        ptype = "array"
    elif json_type == "object":
        ptype = "object"
    else:
        ptype = "string"

    default = prop.get("default")
    if ptype == "object" and required:
        group = {key: _deref(value, root) for key, value in (prop.get("properties") or {}).items()}
        inner = {key: value.get("default") for key, value in group.items()}
        if default is None and inner and None not in inner.values():
            default = inner  # a group of settings that all have a default has one too
        if len(group) == 1 and (choices := next(iter(group.values())).get("enum")):
            enum = [{next(iter(group)): item} for item in choices]  # one choice, only wrapped

    return ParamField(
        name=name,
        type=ptype,
        title=prop.get("title") or name.replace("_", " ").title(),
        description=prop.get("description", "") or "",
        required=required,
        default=default,
        enum=list(enum) if isinstance(enum, list) else None,
        minimum=prop.get("minimum"),
        maximum=prop.get("maximum"),
        # A list says of its items what they are.
        format=_deref(prop.get("items") or {}, root).get("format") if ptype == "array" else prop.get("format"),
        is_file=ptype == "file",
    )


def _pick_primary_text(fields: list[ParamField], unions: set | frozenset = frozenset()) -> Optional[str]:
    """Choose the field the user's main prompt text should populate.
    ``unions``: inputs that also take something other than text (an image size
    by name or by pixels), so never the prompt."""
    by_name = {f.name: f for f in fields}
    named = [f for n in _PRIMARY_TEXT_FIELDS if (f := by_name.get(n)) and f.type == "string" and not f.is_file]
    if named:
        # A speech model's required "text" is what it says; its optional
        # "prompt" beside it is only a style hint.
        return next((f for f in named if f.required), named[0]).name
    # Otherwise: first required free-text string with no enum/format; an ID is no text.
    for f in fields:
        if (f.required and f.type == "string" and not f.enum and not f.is_file and f.name not in unions
                and name_words(f.name)[-1] not in ("id", "ids")):
            return f.name
    return None


def _with_components(schema: dict, root: dict) -> dict:
    """``schema`` plus only the components it reaches, so it stands alone."""
    found: dict[str, dict] = {}
    queue: list[Any] = [schema]
    while queue:
        node = queue.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1]
                if name not in found:
                    found[name] = _resolve_ref(ref, root)
                    queue.append(found[name])
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return {**schema, "components": {"schemas": found} if found else {}}


def input_schema_of(openapi: dict) -> Optional[dict]:
    """The model's input schema, pruned to what it uses. None when it has none."""
    schema = _find_input_schema(openapi)
    if not schema or not isinstance(schema.get("properties", {}), dict):
        return None
    return _with_components(schema, openapi)


def output_schema_of(openapi: dict) -> Optional[dict]:
    """The schema of the finished request's reply, pruned the same way."""
    paths = openapi.get("paths")
    for path, methods in (paths.items() if isinstance(paths, dict) else ()):
        if path.endswith("/requests/{request_id}") and isinstance(methods, dict):
            node: Any = methods
            for key in ("get", "responses", "200", "content", "application/json", "schema"):
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, dict) and (schema := _deref(node, openapi)):
                return _with_components(schema, openapi)
    return None


def schema_from_input(endpoint_id: str, input_schema: dict) -> ModelSchema:
    """A ``ModelSchema`` from a stand-alone input schema (``input_schema_of``)."""
    required_names = set(input_schema.get("required", []) or [])
    fields = [_normalize_field(name, prop, name in required_names, input_schema)
              for name, prop in (input_schema.get("properties") or {}).items() if isinstance(prop, dict)]
    unions = {name for name, prop in (input_schema.get("properties") or {}).items() if isinstance(prop, dict)
              and sum(v.get("type") != "null" for v in prop.get("anyOf") or prop.get("oneOf") or () if isinstance(v, dict)) > 1}
    primary = _pick_primary_text(fields, unions)
    for f in fields:
        f.is_primary_text = f.name == primary
    return ModelSchema(endpoint_id=endpoint_id, fields=fields, primary_text_field=primary, input_schema=input_schema)


def normalize_openapi(endpoint_id: str, openapi: dict) -> Optional[ModelSchema]:
    """Convert a fal OpenAPI document into a normalized ModelSchema."""
    input_schema = input_schema_of(openapi)
    return schema_from_input(endpoint_id, input_schema) if input_schema else None


def _extract_openapi(model_data: dict) -> Optional[dict]:
    """Pull the OpenAPI document out of a fal models-API entry (shape-tolerant)."""
    for key in ("openapi", "openapi_3_0", "openapi-3.0", "openapi3"):
        doc = model_data.get(key)
        if isinstance(doc, dict) and doc:
            return doc
    metadata = model_data.get("metadata", {})
    if isinstance(metadata, dict):
        for key in ("openapi", "openapi_3_0", "openapi-3.0"):
            doc = metadata.get(key)
            if isinstance(doc, dict) and doc:
                return doc
    return None


async def fetch_entries(endpoint_ids: list[str], api_key: Optional[str]) -> list[dict]:
    """The named models' catalog entries with their OpenAPI documents (at most
    10 a call). An endpoint fal does not know is left out. Raises
    :class:`FalRequestFailed` when fal could not be read."""
    params = [("endpoint_id", e) for e in endpoint_ids] + [("expand", "openapi-3.0")]
    headers = {"Authorization": f"Key {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(FAL_MODELS_API, params=params, headers=headers)
            if resp.status_code == 404:
                if len(endpoint_ids) == 1:
                    return []
                # One unknown id can fail the whole call.
                half = len(endpoint_ids) // 2
                return (await fetch_entries(endpoint_ids[:half], api_key)
                        + await fetch_entries(endpoint_ids[half:], api_key))
            if resp.status_code != 200:
                raise FalRequestFailed(f"fal.ai answered HTTP {resp.status_code}.", retry_after(resp))
            models = resp.json().get("models") or []
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        raise FalRequestFailed(f"fal.ai could not be read ({type(e).__name__}).") from None
    return [m for m in models if isinstance(m, dict) and m.get("endpoint_id")]


class FalSchemaService:
    """Normalized input schemas for fal.ai models, parsed once each."""

    MAX_PARSED = 256

    def __init__(self, cache_ttl: int = DEFAULT_SCHEMA_TTL):
        self._cache: dict[str, tuple[float, Optional[ModelSchema]]] = {}
        self._cache_ttl = cache_ttl

    def _cached(self, endpoint_id: str) -> Optional[tuple[float, Optional[ModelSchema]]]:
        entry = self._cache.get(endpoint_id)
        if not entry:
            return None
        ts, _ = entry
        if time.time() - ts > self._cache_ttl:
            return None
        return entry

    def _keep(self, endpoint_id: str, schema: Optional[ModelSchema]) -> Optional[ModelSchema]:
        while len(self._cache) >= self.MAX_PARSED:
            self._cache.pop(next(iter(self._cache)))
        self._cache[endpoint_id] = (time.time(), schema)
        return schema

    def forget(self, endpoint_id: str) -> None:
        """The catalog file has other details for this model now."""
        self._cache.pop(endpoint_id, None)

    def _saved(self, endpoint_id: str) -> Optional[ModelSchema]:
        from app.services.fal_catalog import catalog_service

        model = catalog_service.get(endpoint_id)
        if model is None or not model.schema:
            return None
        return self._keep(endpoint_id, schema_from_input(endpoint_id, json.loads(model.schema)))

    def peek(self, endpoint_id: str) -> Optional[ModelSchema]:
        """The known schema, without any network read (None if not known)."""
        endpoint_id = (endpoint_id or "").strip()
        cached = self._cached(endpoint_id)
        return cached[1] if cached else self._saved(endpoint_id)

    async def get_schema(
        self, endpoint_id: str, api_key: Optional[str] = None, force: bool = False
    ) -> Optional[ModelSchema]:
        """Return the normalized input schema for a model, or None if unavailable.

        Read from fal only when the catalog file lacks this model's current
        details, and saved there. A failed read answers with the schema
        already known, if any, and is never remembered as "no schema".
        """
        from app.services.fal_catalog import catalog_service

        endpoint_id = (endpoint_id or "").strip()
        if not endpoint_id:
            return None
        model = catalog_service.get(endpoint_id)
        if not force and (model is None or model.has_details):
            cached = self._cached(endpoint_id)
            if cached is not None:
                return cached[1]
            if model is not None:
                return self._saved(endpoint_id)

        try:
            entries = await fetch_entries([endpoint_id], api_key)
        except FalRequestFailed as e:
            logger.warning(f"Failed to fetch schema for {endpoint_id}: {e}")
            return self.peek(endpoint_id)
        self.forget(endpoint_id)
        entry = next((m for m in entries if m["endpoint_id"] == endpoint_id), None)
        openapi = _extract_openapi(entry) if entry else None
        if model is not None:
            # Nothing read without the owner's key empties the catalog: it may not see all.
            if "paths" in (openapi or {}) or catalog_service.knows(api_key):
                catalog_service.store_details(endpoint_id, entry)
            return self._saved(endpoint_id)
        try:
            schema = normalize_openapi(endpoint_id, openapi) if openapi else None
        except Exception as e:
            logger.warning(f"Failed to normalize schema for {endpoint_id}: {e}")
            schema = None
        return self._keep(endpoint_id, schema)


# Singleton instance
schema_service = FalSchemaService()
