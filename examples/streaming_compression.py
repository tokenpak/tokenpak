"""Reduce repeated log lines in batches. Reads and writes one batch at a time."""

from collections.abc import Iterable, Iterator
from itertools import islice

from tokenpak.compression.recipe_sdk import RecipeSDK
from tokenpak.compression.recipes import get_oss_engine


def compress_batches(lines: Iterable[str], size: int = 50) -> Iterator[dict]:
    """Limit the buffered line count. A run crossing a boundary is reduced in each batch."""
    if size < 1:
        raise ValueError("size must be positive")
    sdk = RecipeSDK()
    recipe = get_oss_engine().get_recipe("cp-log-output-compression")
    if recipe is None:
        raise RuntimeError("Missing bundled log recipe")
    stream = iter(lines)
    while batch := list(islice(stream, size)):
        yield sdk.apply(recipe, input_text="\n".join(s.rstrip("\r\n") for s in batch))


def sample_lines() -> Iterator[str]:
    for i in range(200):
        yield "ERROR build failed on step 95" if i == 95 else "INFO polling worker"


def main() -> None:
    before = after = peak = 0
    for result in compress_batches(sample_lines()):
        before += result["input_tokens"]
        after += result["output_tokens"]
        peak = max(peak, result["input_tokens"])
        print(result["output"])
    print(f"Estimated batch totals  {before} -> {after} tokens")
    print(f"Largest input batch     {peak} tokens")


if __name__ == "__main__":
    main()
