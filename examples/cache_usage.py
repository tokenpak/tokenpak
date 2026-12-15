"""Reuse local compression work when both the text and budget match."""

from hashlib import sha256

from tokenpak import CacheManager, HeuristicEngine
from tokenpak.compression.engines.base import CompactionHints


def main() -> None:
    cache = CacheManager()
    engine = HeuristicEngine()
    text = "Keep the latest revision. Inspect the test log before editing. " * 20
    budgets = [100, 100, 50, 100]
    hits = 0
    for budget in budgets:
        key = f"heuristic:v1:{budget}:{sha256(text.encode()).hexdigest()}"
        # None denotes a miss here. An empty compressed string is a valid hit.
        result = cache.get(key)
        if result is None:
            status = "miss"
            result = engine.compact(text, CompactionHints(target_tokens=budget))
            cache.set(key, result, ttl=300)
        else:
            status = "hit"
            hits += 1
        print(f"{budget:3d} token target  {status:4}  {len(result)} output characters")
    print(f"Hits {hits}  Misses {len(budgets) - hits}  Hit rate {hits / len(budgets):.0%}")


if __name__ == "__main__":
    main()
