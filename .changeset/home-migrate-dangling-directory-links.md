---
"tokenpak": patch
---

`tokenpak home migrate --apply` reports dangling canonical symlinks that block
legacy directories, including empty directories. It preserves the links and
legacy data, exits with a conflict, and records an incomplete migration so
`tokenpak doctor` tells you to keep the legacy home.
