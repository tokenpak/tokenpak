# Multi-turn chat history

Run `python examples/multi_turn_compression/main.py`. The built-in
`TokenPakMemory` needs no provider connection. It budgets the content of
simple text messages. It retains system and developer instructions, recent
history and a bounded excerpt when space permits.

The excerpt is lossy. Keep exact code and important decisions in critical
blocks outside the history. Allocate extra room for message framing, tool
schemas and the model's reply.
