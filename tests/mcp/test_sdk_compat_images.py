"""
Regression test: tool results from an owned in-proc server keep their text,
images, error flag and annotations when Fluid dispatches them.
"""

import base64

import pytest

from app.mcp.sdk_compat import patch_sdk_server


# A 1x1 transparent PNG.
_PNG_B64 = base64.b64encode(
    base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
).decode()


@pytest.mark.asyncio
async def test_owned_factory_dispatch_preserves_images_errors_and_annotations():
    from app.mcp.inproc import tool, create_tool_server
    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
    from fluid.tools.registry import ToolRegistry

    @tool("capture", "fixture", {"screen": int}, annotations={"readOnlyHint": True})
    async def capture(args):
        return {"isError": True, "content": [
            {"type": "text", "text": f"screen {args['screen']}"},
            {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
        ]}

    config = patch_sdk_server(create_tool_server(name="fixture", tools=[capture]), [capture])
    registry = ToolRegistry()
    assert register_recorded_sdk_servers(registry, {"fixture": config}) == ["fixture"]
    assert capture.annotations == {"readOnlyHint": True}
    result = await registry.dispatch("mcp__fixture__capture", {"screen": 1})
    assert result.is_error and result.text == "screen 1"
    assert result.images[0].data == _PNG_B64
    assert result.images[0].media_type == "image/png"
