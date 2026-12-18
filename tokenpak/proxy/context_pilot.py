"""Paired pilot analyzer. Python 3.10+, standard library, no network.
One CSV per comparison. No free text, names, paths, source or messages.
"""

from __future__ import annotations

import collections
import csv
import io
import math
import random
import re
from fractions import Fraction
from typing import Any

COLUMNS = "cohort,team,task,use_case,model,effort,client,cache,comparator,first,arm,consented,source_verified,accepted,first_pass,incident,input_inclusive,cached,output,retry_part_raw,setup_extra_raw,seconds".split(
    ","
)


BILLED_COLUMNS = COLUMNS + ["currency", "charge_micros"]


def example_csv(*, billed: bool) -> str:
    """A small fixture in which fewer tokens can cost more."""
    columns = BILLED_COLUMNS if billed else COLUMNS
    prefix = "fixture,example,job1,lookup,m,high,c,warm,raw,control,"
    return "\n".join(
        [
            ",".join(columns),
            prefix + "control,0,1,1,1,0,100,90,10,0,0,3" + (",USD,100" if billed else ""),
            prefix + "candidate,0,1,1,1,0,50,0,10,0,0,6" + (",USD,125" if billed else ""),
        ]
    )


def price_scenario(
    report: dict[str, Any], *, read_weight: float, output_weight: float
) -> dict[str, Any]:
    """Keep modeled prices separate from observed charges and the pilot decision."""
    if (
        type(read_weight) not in (int, float)
        or not 0 <= read_weight <= 1
        or type(output_weight) not in (int, float)
        or not 0 <= output_weight <= 10**6
    ):
        raise ValueError("invalid relative prices")
    rows = [report["control"], report["candidate"]]
    if any(not row["accepted"] for row in rows):
        return {"status": "no_accepted_tasks_in_arm"}
    read, output = Fraction(str(read_weight)), Fraction(str(output_weight))
    fixed = [
        (row["fresh"] + row["setup_extra_raw"] + row["output"] * output) / row["accepted"]
        for row in rows
    ]
    cached = [Fraction(row["cached"], row["accepted"]) for row in rows]
    control, candidate = [a + b * read for a, b in zip(fixed, cached)]
    gap = cached[0] - cached[1]
    crossing = (fixed[1] - fixed[0]) / gap if gap else None
    return dict(
        status="modeled",
        read_weight=read_weight,
        output_weight=output_weight,
        unit="fresh_input_equivalents_per_accepted_task",
        control=float(control),
        candidate=float(candidate),
        saving_pct=float(100 * (control - candidate) / control) if control else None,
        break_even_read_weight=float(crossing)
        if crossing is not None and 0 <= crossing <= 1
        else None,
        cheaper="candidate" if candidate < control else "control" if control < candidate else "tie",
    )


def assess_csv(text: str) -> dict[str, Any]:
    reader = csv.DictReader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True)
    if reader.fieldnames not in (COLUMNS, BILLED_COLUMNS):
        raise ValueError("unexpected pilot columns")
    return assess(reader)


def parse(s: dict[str, str]) -> dict[str, Any]:
    if set(s) not in (set(COLUMNS), set(BILLED_COLUMNS)) or any(
        not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,72}", v) for v in s.values()
    ):
        raise ValueError("Malformed value or unexpected column")
    if s["arm"] not in ("control", "candidate") or s["first"] not in (
        "control",
        "candidate",
    ):
        raise ValueError("invalid arm")
    if s["cohort"] not in ("internal", "external", "fixture"):
        raise ValueError("invalid cohort")
    if s["cohort"] == "external" and s["consented"] != "1":
        raise ValueError("external records require consent")
    if any(s[k] not in ("0", "1") for k in COLUMNS[11:16]):
        raise ValueError("binary fields require 0 or 1")
    v: dict[str, Any] = dict(s)
    if "currency" in s:
        if not re.fullmatch(r"[A-Z]{3}", s["currency"]) or not re.fullmatch(
            r"[0-9]{1,18}", s["charge_micros"]
        ):
            raise ValueError("invalid measured charge")
        v["charge_micros"] = int(s["charge_micros"])
    for k in COLUMNS[11:21]:
        if not s[k].isdigit():
            raise ValueError("invalid count")
        v[k] = int(s[k])
    v["seconds"] = float(v["seconds"])
    v["raw"] = v["input_inclusive"] + v["output"] + v["setup_extra_raw"]
    v["fresh"] = v["input_inclusive"] - v["cached"]
    if (
        not math.isfinite(v["seconds"])
        or not 0 <= v["seconds"] <= 10**12
        or v["fresh"] < 0
        or v["raw"] <= 0
        or v["retry_part_raw"] > v["raw"] - v["setup_extra_raw"]
        or v["first_pass"] > v["accepted"]
        or (v["first_pass"] and v["retry_part_raw"])
    ):
        raise ValueError("inconsistent counters")
    return v


def ratio(pairs, metric="raw"):
    raw = [sum(p[i][metric] for p in pairs) for i in (0, 1)]
    ok = [sum(p[i]["accepted"] for p in pairs) for i in (0, 1)]
    if not min(ok) or not raw[0]:
        return None
    control = raw[0] * ok[1]
    return 100 * (control - raw[1] * ok[0]) / control


def assess(records):
    paired = collections.defaultdict(dict)
    for raw in records:
        row = parse(raw)
        key = (row["team"], row["task"])
        if row["arm"] in paired[key]:
            raise ValueError("duplicate task arm")
        paired[key][row["arm"]] = row
    if not paired:
        return {"status": "awaiting paired records", "pairs": 0, "validated": False}
    pairs = []
    groups = collections.defaultdict(list)
    orders = collections.Counter()
    for key, p in paired.items():
        if set(p) != {"control", "candidate"}:
            raise ValueError("incomplete task pair")
        a, b = p["control"], p["candidate"]
        if any(a[k] != b[k] for k in COLUMNS[:10]):
            raise ValueError("conditions differ within pair")
        pairs.append((a, b))
        groups[a["team"]].append((a, b))
        orders[a["first"]] += 1
    for k in ["use_case", "cohort", "comparator", "model", "effort", "client"]:
        if len({p[0][k] for p in pairs}) != 1:
            raise ValueError("split separate comparisons into separate files")
    currencies = {r.get("currency") for pair in pairs for r in pair}
    if len(currencies) != 1:
        raise ValueError("do not mix currencies or billed and unbilled records")
    currency = currencies.pop()
    delta = ratio(pairs)
    why = []
    samples: dict[str, list[float]] = {"raw": []}
    if currency:
        samples["charge_micros"] = []
    if pairs[0][0]["cohort"] != "external":
        why.append("no external cohort")
    if len(groups) < 3:
        why.append("fewer than three independent teams")
    if len(pairs) < 30:
        why.append("fewer than thirty paired tasks")
    if min(orders["control"], orders["candidate"]) < len(pairs) * 0.35:
        why.append("imbalanced run order")
    if any(not x["source_verified"] for p in pairs for x in p):
        why.append("unverified receipts")
    if any(x["incident"] for p in pairs for x in p):
        why.append("critical incident")
    if any(b["accepted"] < a["accepted"] or b["first_pass"] < a["first_pass"] for a, b in pairs):
        why.append("paired correctness regression")
    if delta is None or delta < 10:
        why.append("practical benefit below threshold or undefined")
    if len(groups) >= 3 and len(pairs) >= 30:
        rng = random.Random(12015)
        teams = list(groups.values())
        for _ in range(3000):
            resampled = [
                pair for g in rng.choices(teams, k=len(teams)) for pair in rng.choices(g, k=len(g))
            ]
            for metric, values in samples.items():
                v = ratio(resampled, metric)
                if v is not None:
                    values.append(v)

    def interval(metric):
        values = sorted(samples[metric])
        return [values[74], values[2925]] if len(values) == 3000 else [None, None]

    lower, upper = interval("raw")
    if lower is None or lower <= 0:
        why.append("efficiency benefit uncertain")
    billing = None
    if currency:
        measured = ratio(pairs, "charge_micros")
        bounds = interval("charge_micros")
        billing = dict(
            currency=currency,
            saving_per_accepted_pct=measured,
            paired_cluster_interval_pct=bounds,
        )
        if measured is None or measured <= 0:
            why.append("no measured charge reduction per accepted task")
        if bounds[0] is None or bounds[0] <= 0:
            why.append("charge reduction uncertain")
    # One-sided 95% exact bound on losing a control success, if no losses.
    denom = sum(a["accepted"] for a, b in pairs)
    lost = sum(a["accepted"] and not b["accepted"] for a, b in pairs)
    risk = 1 - 0.05 ** (1 / denom) if denom and not lost else 1.0
    if risk > 0.05:
        why.append("cannot rule out a correctness loss over five percentage points")

    def total(i):
        t = {
            k: sum(p[i][k] for p in pairs)
            for k in (
                "accepted",
                "first_pass",
                "incident",
                "raw",
                "fresh",
                "cached",
                "output",
                "retry_part_raw",
                "setup_extra_raw",
                "seconds",
            )
        }
        t["raw_per_accepted"] = t["raw"] / t["accepted"] if t["accepted"] else None
        t["seconds_per_accepted"] = t["seconds"] / t["accepted"] if t["accepted"] else None
        if currency:
            charge = sum(p[i]["charge_micros"] for p in pairs)
            t["charge_micros"] = charge
            t["charge_micros_per_accepted"] = charge / t["accepted"] if t["accepted"] else None
        return t

    return dict(
        pairs=len(pairs),
        teams=len(groups),
        orders=dict(orders),
        billing=billing,
        control=total(0),
        candidate=total(1),
        saving_per_accepted_pct=delta,
        paired_cluster_interval_pct=[lower, upper],
        loss_risk_upper_if_independent=risk,
        screen_pass=not why,
        holds=why,
        validated=False,
        status="independent review required" if not why else "held",
    )
