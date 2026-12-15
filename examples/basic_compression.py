"""Compact prose locally with the TokenPak heuristic engine."""

import argparse
from pathlib import Path

from tokenpak import HeuristicEngine
from tokenpak.compression.engines.base import CompactionHints

SAMPLE = (
    "Keep the failing test intact. "
    "In order to reproduce the issue, run the cart tests in a new environment. "
    "It is important to note that the problem happens only when the cart is empty.\n"
) * 12


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, help="UTF-8 input file (default is sample text)")
    parser.add_argument("--budget", type=int, default=160, help="Estimated token target")
    parser.add_argument("--output", type=Path, help="Optional new file for the excerpt")
    args = parser.parse_args()
    if args.budget <= 0:
        parser.error("--budget must be positive")
    try:
        text = args.file.read_text(encoding="utf-8") if args.file else SAMPLE
        result = HeuristicEngine().compact(text, CompactionHints(target_tokens=args.budget))
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(result)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print("Token estimates at four characters per token")
    print(f"Original tokens    {(len(text) + 3) // 4}")
    print(f"Compressed tokens  {(len(result) + 3) // 4}")
    print(f"Characters removed {len(text) - len(result)}")
    print(result[:300] + ("..." if len(result) > 300 else ""))


if __name__ == "__main__":
    main()
