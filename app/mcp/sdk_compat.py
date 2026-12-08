"""Host-owned tool assembly.

Fluid InprocServer instances carry their tools directly; Fluid dispatches them.
"""

import logging

logger = logging.getLogger(__name__)


def patch_sdk_server(server_cfg: dict, tools: list) -> dict:
    """Record a server's tools for the fluid harness and return the config.

    Args:
        server_cfg: The dict returned by create_tool_server().
        tools: The same tools list passed to create_tool_server().

    Returns:
        The same dict.
    """
    # Every in-proc server passes through here with its raw @tool objects
    # still in hand — record the pair so the fluid harness can re-register the
    # same tools on its own registry (see provider/sdk_tool_records.py).
    try:
        from app.core.provider.sdk_tool_records import record_sdk_server_tools
        record_sdk_server_tools(server_cfg, tools)
    except Exception:
        logger.debug("sdk tool recording skipped", exc_info=True)

    return server_cfg
