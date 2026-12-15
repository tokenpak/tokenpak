"""Show how a local conversation budget handles earlier chat and a new user turn."""

from tokenpak.sdk.langchain import TokenPakMemory


def main() -> None:
    memory = TokenPakMemory(budget=100)
    memory.add_message("system", "Use the existing test framework.")
    for turn in range(1, 12):
        memory.add_message("user", f"Review change {turn} and its tests.")
        memory.add_message("assistant", f"Change {turn} still needs an empty-cart test.")
    memory.add_message("user", "Which test is missing in change 11?")
    for message in memory.get_history():
        print(f"{message['role']:10} {message['content']}")
    print("Message content estimates", memory.token_usage)


if __name__ == "__main__":
    main()
