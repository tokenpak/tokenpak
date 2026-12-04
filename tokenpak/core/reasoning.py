"""Client effort labels recognized without changing their relative meaning."""

# Shared by internal callers through explicit imports.
__all__ = ()

REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
