"""Budget native AgentChat history or a custom get_context() method.

Use TokenPakConversationHook.compress_agent(agent) before the run and
restore_agent(agent) in a finally block to remove the temporary hook.
The standalone TokenPakAssistant helper also supports offline handoffs.
"""

from tokenpak.sdk.autogen._conversation import TokenPakAssistant

from .context import (
    AgentContextConfig,
    TokenPakCompressionReport,
    TokenPakConversationHook,
)

__version__ = "0.1.0"
__all__ = [
    "TokenPakConversationHook",
    "TokenPakCompressionReport",
    "AgentContextConfig",
    "TokenPakAssistant",
]
