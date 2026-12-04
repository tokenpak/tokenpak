---
"tokenpak": patch
---

Preserve YAML line endings when `tokenpak home migrate` adds settings from the
legacy home. Appended sections keep the existing text intact and use its first
line ending; plain YAML rewrites use the same ending. Backups keep the original bytes.
