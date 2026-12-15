"""Claude Code CLI requests use the same message protocol as generic clients."""

from tokenpak.sdk.generic import GenericAdapter


class ClaudeCLIAdapter(GenericAdapter):
    """Forward CLI messages with a distinct provider name for attribution."""

    provider_name = "claude_cli"


__all__ = ["ClaudeCLIAdapter"]
