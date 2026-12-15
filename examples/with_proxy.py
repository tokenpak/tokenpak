"""Estimate the next six turns locally, or preview a running TokenPak proxy on request."""

import argparse

from tokenpak.proxy.reroute import RerouteConfig, evaluate_reroute
from tokenpak.sdk import TokenPakAdapterError, TokenPakClient


def preview(proxy: str | None = None) -> dict:
    """Use synthetic inputs and request a decision without writing a handoff."""
    model = "claude-sonnet-4-6"
    messages = [{"role": "user", "content": "Switch tasks. Review the new checkout page."}]
    if proxy:
        with TokenPakClient(base_url=proxy, timeout_s=5) as client:
            return client.reroute(
                model,
                messages,
                history_tokens=40_000,
                cache_state="expired",
                drift=0.9,
                horizon_turns=6,
                include_handoff=False,
            )

    # Supply config and estimates explicitly so the example needs no session database.
    return evaluate_reroute(
        {"model": model, "messages": messages},
        config=RerouteConfig(write_handoff_pak=False),
        history_tokens_override=40_000,
        cache_state_override="expired",
        drift_override=0.9,
        horizon_turns_override=6,
        include_handoff=False,
    ).to_dict()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy", help="Explicit TokenPak proxy URL for a reroute preview")
    args = parser.parse_args()
    try:
        result = preview(args.proxy)
    except TokenPakAdapterError as exc:
        parser.error(str(exc))
    costs = result["economics"]
    print(f"Forecast only  {result['model']} over {result['horizon_turns']} turns")
    print(f"Pricing source {costs['pricing_source']}")
    print(f"Cache assumptions used  {costs['assumed_cache_rates']}")
    print(f"Continue       USD {costs['continue_horizon_usd']:.4f}")
    print(f"Fresh session  USD {costs['cold_start_horizon_usd']:.4f}")
    print(f"Recommendation {result['action']}")


if __name__ == "__main__":
    main()
