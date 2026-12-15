---
"tokenpak": minor
---

Add opt-in APIs for bounded coding prompts. `ContextPack.compile(strict=True)` and `pack_prompt(..., strict=True)` fit the whole rendered prompt, separators included, in the budget and raise `ValueError` instead of cutting a critical block. `python -m tokenpak.sdk` builds a local coding prompt from named files or a pipe and can print a JSON selection report. `RecipeSDK.apply_builtin` applies one packaged recipe by name and `RecipeSDK.apply` applies a recipe file or catalog record, each returning the output with a receipt. `RecipeSDK` and `RecipeValidationError` are importable from `tokenpak`. `CompiledResult.to_anthropic` accepts an optional user turn. `tokenpak.sdk.autogen._conversation` provides the standalone `TokenPakAssistant` and `budget_history` helpers that the AutoGen adapters import.

The TypeScript `TokenPak.compile` accepts `{strict, maxPromptTokens}`. `CompiledPack` adds a `report` content budget receipt and `promptTokens`. Without options, compile output is unchanged.

The public API snapshot adds `tokenpak.RecipeSDK` and `tokenpak.RecipeValidationError`. No entry is removed or changed.
