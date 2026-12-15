# Cache repeated compression work

Run `python examples/cache_management/main.py` with TokenPak installed.
The third document repeats the first, so it reuses the local result.

```python
from tokenpak import CacheManager

cache = CacheManager()
missing = object()
cache.set("example", "already computed", ttl=60)
value = cache.get("example", default=missing)
if value is not missing:
    print(value)
```

A sentinel distinguishes a miss from a cached empty string or `None`. Use
the prompt content, budget, engine and other settings that affect the result
to build the key. Each manager keeps its own in-process cache.
