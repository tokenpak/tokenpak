---
"tokenpak": patch
---

`tokenpak home migrate --apply` no longer reports a migration as done when items
were left unresolved. A database whose schema differs from the one in `~/.tpk`
is not merged and nothing is copied from it, yet the run used to print "Done",
exit 0, write a finished receipt and let `tokenpak doctor` stop warning about the
split home, which invited removing the only copy of that history. An apply that
leaves any conflict now lists the items, says which ones have no copy in
`~/.tpk` and which have a `.legacy` file beside the `~/.tpk` one, tells you to
keep `~/.tokenpak`, and exits 1. The JSON report keeps its fields and adds
`outcome`, `unresolved` and `receipt`. A dry run still changes nothing and exits 0.

The receipt records `status` and the unresolved items. `tokenpak doctor` warns
about an incomplete migration, including receipts from earlier releases whose
summary shows conflicts, and an earlier receipt is removed before an apply starts,
so a run that stops part-way cannot leave an old success standing. If the receipt
cannot be written the run says so and exits 1 instead of claiming it finished.
The incomplete-migration warning does not depend on which files `tokenpak doctor`
treats as home state, so a home holding only a ledger such as `cost.db` is covered,
and the general "both homes exist" warning no longer tells you to remove
`~/.tokenpak`; it says to keep it until a migration has finished with nothing
unresolved. A clean apply is unchanged and can be repeated. No public symbol is removed or
renamed.

Apply can copy legacy `config.yaml` into an empty destination or add
legacy-only settings to an existing canonical YAML file while keeping
canonical values. Appending whole top-level entries preserves the canonical
comments. A nested merge rewrites the file as plain YAML and drops comments,
as can a top-level addition that requires a rewrite. Before either an append
or a rewrite, apply backs up the original at
`~/.tpk/backups/home-migrate-<time>/config.yaml`. A first copy has no
canonical file to back up. Differing values or a YAML merge the planner
cannot safely perform can leave an unresolved `config.yaml.legacy` copy.

In the default canonical home, doctor reports
`Ignored settings    <count> only in <legacy-home>/config.yaml` when
both files can be read as YAML settings and the legacy file contains keys
the canonical file lacks. After a completed migration, the row returns
only if doctor detects a newer write to the legacy YAML and it still has
missing keys. Review the dry-run plan to see whether apply can add them.
