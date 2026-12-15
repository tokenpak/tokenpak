"""Compare two input budgets against the same context using actual compile reports."""

from tokenpak import ContextPack, PackBlock
from tokenpak.core.tokens import tokenizer_name


def main() -> None:
    print(f"Prompt estimates using {tokenizer_name() or 'chars/4'}")
    print("Budget  Input  Output  Saved  Included blocks")
    for budget in (80, 240):
        pack = ContextPack(budget=budget)
        pack.add(
            PackBlock("task", "instructions", "Explain the failing test.", priority="critical")
        )
        pack.add(PackBlock("test", "code", "assert parse('') == []", priority="critical"))
        pack.add(PackBlock("docs", "knowledge", "Blank fields must be skipped. " * 12))
        pack.add(PackBlock("older", "conversation", "Earlier build notes. " * 30, priority="low"))
        report = pack.compile(strict=True).report
        print(
            f"{budget:6}  {report.input_tokens:5}  {report.output_tokens:6}  "
            f"{report.tokens_saved:5}  {', '.join(report.final_order)}"
        )


if __name__ == "__main__":
    main()
