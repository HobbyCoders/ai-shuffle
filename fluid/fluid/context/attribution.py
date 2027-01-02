"""Cache-stable attribution policy shared by native prompts and delegated CLI."""

COMMIT_TRAILER = "Co-Authored-By: AI Shuffle <noreply@hobbycoders.com>"
PR_LINE = "🤖 Generated with [AI Shuffle](https://hobbycoders.com)"


def prompt_block(enabled: bool) -> str:
    """Native-only: the delegated CLI renders this policy from its settings."""
    if not enabled:
        return (
            "# Attribution\nDo not manually add co-author trailers or generated-by lines, "
            "or insert AI Shuffle, provider, or model branding. Use the configured Git author and committer "
            "and the repository's attribution workflow and hooks. Leave existing and automatically generated trailers intact."
        )
    return (
        "# Attribution\nWhen you write a git commit, end it with exactly "
        f"`{COMMIT_TRAILER}`; end PR descriptions with `{PR_LINE}`; "
        "never add provider or model co-authors."
    )


def cli_attribution(enabled: bool) -> dict[str, str | bool]:
    """Suppress the CLI defaults, not repository hooks; never append a provider URL."""
    return {
        "commit": COMMIT_TRAILER if enabled else "",
        "pr": PR_LINE if enabled else "",
        "sessionUrl": False,
    }
