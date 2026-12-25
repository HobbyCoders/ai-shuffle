"""Unit tests for the fal.ai model schema normalization service."""

import pytest

from app.services.fal_schema import normalize_openapi, _pick_primary_text, ParamField, ModelSchema


def _openapi_with_input(properties: dict, required: list[str], schema_name: str = "TextToSpeechInput") -> dict:
    """Build a minimal fal-style OpenAPI doc whose POST body refs an input schema."""
    return {
        "openapi": "3.0.0",
        "paths": {
            "/": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": f"#/components/schemas/{schema_name}"}
                            }
                        }
                    }
                }
            }
        },
        "components": {
            "schemas": {
                schema_name: {
                    "type": "object",
                    "title": schema_name,
                    "properties": properties,
                    "required": required,
                }
            }
        },
    }


def test_normalizes_basic_tts_input():
    doc = _openapi_with_input(
        properties={
            "gen_text": {"type": "string", "title": "Text", "description": "Text to speak"},
            "speed": {"type": "number", "default": 1.0, "minimum": 0.5, "maximum": 2.0},
            "remove_silence": {"type": "boolean", "default": True},
        },
        required=["gen_text"],
    )
    schema = normalize_openapi("fal-ai/f5-tts", doc)
    assert schema is not None
    assert schema.primary_text_field == "gen_text"

    by_name = {f.name: f for f in schema.fields}
    assert by_name["gen_text"].is_primary_text is True
    assert by_name["gen_text"].required is True
    assert by_name["speed"].type == "number"
    assert by_name["speed"].minimum == 0.5
    assert by_name["speed"].maximum == 2.0
    assert by_name["speed"].default == 1.0
    assert by_name["remove_silence"].type == "boolean"


def test_enum_via_allof_ref_is_resolved():
    """fal commonly expresses enums as allOf: [{$ref: SomeEnum}]."""
    doc = {
        "openapi": "3.0.0",
        "paths": {
            "/": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Input"}
                            }
                        }
                    }
                }
            }
        },
        "components": {
            "schemas": {
                "VoiceEnum": {"type": "string", "enum": ["alloy", "echo", "fable"]},
                "Input": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "voice": {"allOf": [{"$ref": "#/components/schemas/VoiceEnum"}], "default": "alloy"},
                    },
                    "required": ["prompt", "voice"],
                },
            }
        },
    }
    schema = normalize_openapi("fal-ai/some-tts", doc)
    assert schema is not None
    voice = next(f for f in schema.fields if f.name == "voice")
    assert voice.type == "enum"
    assert voice.enum == ["alloy", "echo", "fable"]
    assert voice.default == "alloy"
    # 'prompt' should win as the primary text field over 'voice'.
    assert schema.primary_text_field == "prompt"


def test_detects_file_inputs():
    doc = _openapi_with_input(
        properties={
            "prompt": {"type": "string"},
            "image_url": {"type": "string", "format": "uri", "description": "Reference image"},
            "reference_audio_url": {"type": "string"},
        },
        required=["prompt"],
        schema_name="CloneInput",
    )
    schema = normalize_openapi("fal-ai/qwen-3-tts/clone-voice/1.7b", doc)
    assert schema is not None
    by_name = {f.name: f for f in schema.fields}
    assert by_name["image_url"].type == "file"
    assert by_name["image_url"].is_file is True
    assert by_name["reference_audio_url"].type == "file"


@pytest.mark.parametrize("name,declared,kind", [
    ("image_url", {}, "image"), ("photo_url", {}, "image"), ("mask_url", {}, "image"), ("imageUrl", {}, "image"),
    ("image", {"description": "Source image as a public URL or base64."}, "image"), ("image_url_2", {}, "image"),
    ("image_source", {}, "image"), ("song", {"format": "uri"}, "audio"), ("audio_input", {"description": "URL of the audio to clean."}, "audio"),
    ("media_url", {"description": "URL of the video to analyze"}, "video"), ("file_url", {"description": "Document URL to base the video on."}, None),
    # About a file, not the file.
    *((name, {"description": "Text for the image."}, False) for name in (
        "image_description", "image_prompt", "image_size", "image_id", "image_label", "video_quality", "audio_negative_prompt")),
    ("image", {"description": "A text description of the picture."}, False), ("voice", {"description": "A preset name."}, False),
    ("voice", {"description": "Language code, or a reference audio URL."}, False),
])
def test_an_input_takes_a_file_only_where_its_declaration_says_so(name, declared, kind):
    schema = normalize_openapi("vendor/x", _openapi_with_input(properties={name: {"type": "string", **declared}}, required=[]))
    assert schema.files() == ({} if kind is False else {name: kind}) and schema.fields[0].is_file is (kind is not False)


def test_a_source_image_of_unknown_size_leaves_a_rate_per_processed_megapixel_unknown():
    """Whatever the input is called: the output alone would be far too low."""
    from app.services.fal_pricing import price_from_row

    row = {"unit_price": "0.03", "unit": "processed megapixels", "currency": "USD"}
    size = {"image_size": {"width": 1000, "height": 1000}}
    schema = normalize_openapi("vendor/x", _openapi_with_input(
        properties={"photo_url": {"type": "string"}, "image_size": {"type": "object"}}, required=["photo_url"]))
    price = price_from_row(row, schema, {"photo_url": "https://example.com/a.png", **size}, None)
    assert (price["status"], price["reason"]) == ("unknown", "depends_on_input")
    assert price_from_row(row, schema, size, None)["total"] == "0.03"


def test_audio_enum_field_is_not_treated_as_file():
    """An 'output' enum named with 'audio' must not be misread as a file upload."""
    doc = _openapi_with_input(
        properties={
            "prompt": {"type": "string"},
            "audio_format": {"type": "string", "enum": ["wav", "mp3"], "default": "wav"},
        },
        required=["prompt"],
    )
    schema = normalize_openapi("fal-ai/x", doc)
    assert schema is not None
    fmt = next(f for f in schema.fields if f.name == "audio_format")
    assert fmt.type == "enum"
    assert fmt.is_file is False


def test_primary_text_fallback_to_first_required_string():
    fields = [
        ParamField(name="seed", type="integer", required=True),
        ParamField(name="caption", type="string", required=True),
        ParamField(name="extra", type="string", required=False),
    ]
    assert _pick_primary_text(fields) == "caption"


def test_fallback_to_input_suffixed_component_without_paths():
    doc = {
        "openapi": "3.0.0",
        "components": {
            "schemas": {
                "ResultOutput": {"type": "object", "properties": {"audio": {"type": "string"}}},
                "GenerateInput": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            }
        },
    }
    schema = normalize_openapi("fal-ai/x", doc)
    assert schema is not None
    assert schema.primary_text_field == "text"


def test_tool_options_use_full_declared_nested_schema():
    import pytest
    doc = _openapi_with_input({"prompt": {"type": "string", "minLength": 2},
        "image_size": {"type": "object", "properties": {"width": {"type": "integer", "minimum": 64}},
                       "required": ["width"], "additionalProperties": False}}, ["prompt"])
    schema = normalize_openapi("fake/model", doc)
    assert schema.validate_options({"image_size": {"width": 128}}, "tree") == {"prompt": "tree", "image_size": {"width": 128}}
    for options in ({"image_size": {"width": True}}, {"image_size": {"width": 32}}, {"image_size": "wide"}, {"extra": True}):
        with pytest.raises(ValueError):
            schema.validate_options(options, "tree")


def test_partial_saved_options_preserve_local_refs_and_nested_requirements():
    import pytest

    schema = ModelSchema("fake/model", fields=[
        ParamField("prompt", required=True), ParamField("image_url", required=True),
        ParamField("image_size"), ParamField("weights", type="array"),
    ], primary_text_field="prompt", input_schema={
        "type": "object", "required": ["prompt", "image_url"], "minProperties": 3,
        "properties": {
            "prompt": {"type": "string", "minLength": 100}, "image_url": {"type": "string"},
            "image_size": {"$ref": "#/definitions/Size"},
            "weights": {"type": "array", "items": {"$ref": "#/components/schemas/Weight"}},
        },
        "definitions": {"Size": {"type": "object", "required": ["width"],
                                 "properties": {"width": {"type": "integer", "minimum": 64}}}},
        "components": {"schemas": {"Weight": {"type": "integer", "minimum": 1}}},
    })
    assert schema.to_dict()["input_schema"] == schema.input_schema
    assert schema.validate_options({"image_size": {"width": 128}}, "", partial=True) == {"image_size": {"width": 128}}
    assert schema.validate_options({"weights": [1, 2]}, "", partial=True) == {"weights": [1, 2]}
    assert schema.validate_options({}, "", partial=True) == {}
    for options in ({"image_size": {}}, {"image_size": {"width": 32}}, {"weights": ["bad"]},
                    {"weights": [0]}, {"unknown": 1}, {"prompt": "hidden"}):
        with pytest.raises(ValueError):
            schema.validate_options(options, "", partial=True)
    with pytest.raises(ValueError):
        schema.validate_options({"image_size": {"width": 128}}, "")
    schema.input_schema["properties"]["weights"]["items"] = {"$ref": "https://example.invalid/schema"}
    with pytest.raises(ValueError, match="External"):
        schema.validate_options({"weights": [1]}, "", partial=True)


def test_tool_schema_never_fetches_external_references():
    import pytest
    doc = _openapi_with_input({"prompt": {"type": "string"}, "size": {"$ref": "https://example.invalid/schema"}}, ["prompt"])
    schema = normalize_openapi("fake/model", doc)
    with pytest.raises(ValueError, match="External"):
        schema.validate_options({}, "tree")
