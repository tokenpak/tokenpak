---
title: "crewai-tokenpak"
description: "crewai-tokenpak"
status: active
maintainer: tokenpak
created: 2026-03-11
tags: [project]
---
# crewai-tokenpak

TokenPak integration for CrewAI.

## Installation
This code is part of `tokenpak`. The name `crewai-tokenpak` is not published. Do not install it from PyPI.

```
pip install tokenpak crewai
```

## Quick Start
```python
from tokenpak.sdk.crewai import TokenPakCrew, TokenPakContext

ctx = TokenPakContext(total_budget=8000)
ctx.register_agent("researcher", budget=4000)
```

See: https://github.com/tokenpak/tokenpak-spec
