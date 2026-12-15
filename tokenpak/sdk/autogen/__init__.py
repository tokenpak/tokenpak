"""Budget native AgentChat history or a custom get_context() method.

Use TokenPakConversationHook.compress_agent(agent) before the run and
restore_agent(agent) in a finally block to remove the temporary hook.
The TokenPakAssistant helper also supports offline handoffs.
"""

from .context import (
    AgentContextConfig,
    TokenPakAssistant,
    TokenPakCompressionReport,
    TokenPakConversationHook,
)

__version__ = "0.1.0"
__all__ = [
    "TokenPakConversationHook",
    "TokenPakAssistant",
    "TokenPakCompressionReport",
    "AgentContextConfig",
    "assistant",
    "context",
    "examples",
    "groupchat",
    "message",
]
