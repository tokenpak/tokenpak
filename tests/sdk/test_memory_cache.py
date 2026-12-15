# SPDX-License-Identifier: Apache-2.0
"""Exercise the public cache API with fake time and local data."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from tokenpak import CacheManager
from tokenpak.cache.stable_cache import StableCache
from tokenpak.cache.volatile_cache import VolatileCache


@pytest.fixture(params=[VolatileCache, StableCache])
def cache_type(request):
    return request.param


@pytest.mark.parametrize("times", [(1, 300), (300, 1)])
def test_automatic_update_keeps_one_current_value(times):
    with CacheManager() as manager:
        manager.set("file", "outdated", ttl=times[0])
        manager.set("file", "new", ttl=times[1])
        assert manager.get("file") == "new"
        assert manager.volatile.size() + manager.stable.size() == 1
        assert "threshold" in repr(manager)
        assert manager.delete("file")
        assert not manager.delete("file")


def test_old_entry_does_not_reappear_after_ttl_change(monkeypatch):
    now = 100.0
    monkeypatch.setattr("time.monotonic", lambda: now)
    manager = CacheManager()
    manager.set("file", "outdated")
    manager.set("file", "new", ttl=1)
    now += 10
    assert manager.get("file", default="reload") == "reload"


def test_explicit_layers_can_still_hold_different_versions():
    manager = CacheManager()
    manager.set("k", "a", layer="stable")
    manager.set("k", "b", layer="volatile")
    assert manager.get("k", layer="stable") == "a"
    assert manager.get("k", layer="volatile") == manager.get("k") == "b"
    manager.clear("volatile")
    assert manager.get("k") == "a"
    manager.clear()
    assert manager.get("k") is None
    for call in (
        lambda: manager.get("k", layer="typo"),
        lambda: manager.set("k", "x", layer="typo"),
        lambda: manager.clear("typo"),
    ):
        with pytest.raises(ValueError, match="layer"):
            call()


def test_manager_serializes_layer_switches():
    manager = CacheManager()
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda n: manager.set("k", n, ttl=60 if n % 2 else 600), range(500)))
    assert manager.volatile.size() + manager.stable.size() == 1
    assert manager.get("k") in range(500)


def test_structured_and_string_keys_do_not_collide(cache_type):
    cache = cache_type()
    cache.set({"b": 2, "a": 1}, "object")
    cache.set('{"a":1,"b":2}', "literal")
    assert cache.get({"a": 1, "b": 2}) == "object"
    assert cache.get('{"a":1,"b":2}') == "literal"


def test_cached_none_is_a_hit(cache_type):
    cache = cache_type()
    cache.set("k", None)
    assert cache.is_cached("k")
    assert cache.get("k", "miss") is None
    assert cache.get("missing", "miss") == "miss"
    manager = CacheManager()
    manager.set("k", None, ttl=100)
    assert manager.get("k", default="miss") is None


def test_zero_capacity_and_ttl_do_not_evict_unrelated_values(cache_type):
    disabled = cache_type(max_size=0)
    disabled.set("k", "v")
    assert disabled.size() == 0
    cache = cache_type(max_size=1)
    cache.set("keep", "live")
    cache.set("gone", "obsolete", ttl=0)
    assert cache.retrieve("keep") == "live"
    assert cache.get("gone") is None
    cache.set("keep", "old", ttl=0)
    assert not cache.is_cached("keep")


def test_exact_expiry_and_sweep(cache_type, monkeypatch):
    now = 42.0
    monkeypatch.setattr("time.monotonic", lambda: now)
    cache = cache_type(ttl=1.5)
    for key in ("x", "y", "z"):
        cache.set(key, "ok")
    assert cache.size() == 3
    now += 1.5
    assert cache.size() == 0
    assert not cache.is_cached("x")
    assert cache.get("y") is None
    if isinstance(cache, VolatileCache):
        assert cache.sweep() == 1
    assert "size=0" in repr(cache)


@pytest.mark.parametrize("bad", [True, -1, float("inf"), float("nan"), "one"])
def test_invalid_ttl_or_capacity(cache_type, bad):
    with pytest.raises(ValueError, match="ttl"):
        cache_type(ttl=bad)
    with pytest.raises(ValueError, match="max_size"):
        cache_type(max_size=bad)
    with pytest.raises(ValueError, match="ttl"):
        cache_type().set("k", "v", ttl=bad)
    with pytest.raises(ValueError, match="ttl"):
        CacheManager().set("k", "v", ttl=bad)


def test_stable_evicts_least_recently_used_and_volatile_evicts_oldest(cache_type):
    cache = cache_type(max_size=2)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1
    cache.set("c", 3)
    assert cache.get("a" if cache_type is StableCache else "b") is not None
    assert cache.size() == 2
