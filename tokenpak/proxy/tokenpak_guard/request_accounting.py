# SPDX-License-Identifier: Apache-2.0
"""Own accounting from request preflight through the actual provider sends."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, replace
from typing import Any

from tokenpak.core import shared_json
from tokenpak.proxy._failed_send import NOT_SENT_EXCEPTIONS as _NOT_SENT_EXCEPTIONS
from tokenpak.proxy._failed_send import was_not_processed as _was_not_processed

from . import _explain
from .contracts import GuardOutcome, _cost, _micros, _usd
from .reservation import (
    Projection,
    ReservationStore,
    ReservationUnavailable,
    pessimistic_output_reservation,
)
from .rolling_caps import RollingCapsConfig

_log = logging.getLogger(__name__)


def _request_config(intent=None):
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

    from .policy import (
        SpendGuardConfig,
        _coerce_bool_strict,
        load_config,
        resolve_guard_env,
    )
    from .serving_basis import check_environment, check_policy, explicitly_disabled

    # Explicitly disabled accounting must not add config I/O to forwarding.
    # The existing guard still resolves its own policy when durable mode is off.
    check_environment(intent)
    if explicitly_disabled():
        return SpendGuardConfig(reservations_enabled=False)
    try:
        config = _effective_config()
    except FileNotFoundError:
        # Legacy forwarding accepts an absent config. An explicit durable opt-in
        # (via either canonical or legacy env var) must instead refuse a missing
        # configured file, whose limits are unknown.
        res_val, res_key = resolve_guard_env(
            "TOKENPAK_GUARD_RESERVATIONS_ENABLED",
            "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED",
        )
        if res_key is not None and _coerce_bool_strict(res_val, name=res_key):
            raise
        config = load_config(raw_config={})
    check_policy(config, intent)
    return config


def _admission_config(intent=None):
    """The settings that decide a request now, for a display of them.

    With durable reservations, admission reads the file for each request. Without them
    it uses the settings from the start. Raises when admission refuses each request
    because the settings do not work.
    """
    from .policy import load_config

    config = _request_config(intent)
    return config if config.enabled and config.reservations_enabled else load_config()


class RequestAccounting:
    _finished = False

    def __init__(self, owner, headers, *, ledger_path: str | None = None):
        from tokenpak.proxy.request_pipeline import _resolve_agent_id, _resolve_session_id

        self.serving_basis = getattr(owner, "_guard_serving_basis", None)
        self.config = _request_config(self.serving_basis)
        from .policy import validate_accounting_basis

        validate_accounting_basis(self.config)
        self.store = None
        self.ref = None
        self.attempts = 0
        self.unreached = 0
        self.unsent = 0  # Attempts of which no part left this host.
        self.batch_settled = False
        self.admission_ticket = None
        self.workload = None
        self.tokens = None
        self.credential_kind = None
        self.price = None
        self.session_id = _resolve_session_id(headers, "")
        self.agent_id = _resolve_agent_id(headers)
        if not self.config.enabled or not self.config.reservations_enabled:
            return
        self.owner_id = owner._guard_snapshot_owner_id
        session_headers = {
            "x-claude-code-session-id",
            "x-tokenpak-session",
            "session-id",
        }
        # Codex names the lead in ``session-id``, and in ``thread-id`` the agent that asks.
        if not any(name.lower() == "session-id" for name in headers):
            session_headers.add("thread-id")
        if any(
            name.lower() in session_headers and value != self.session_id
            for name, value in headers.items()
        ):
            raise ValueError("contradictory session attribution")
        effective_ledger = (
            ledger_path if ledger_path is not None else getattr(owner.monitor, "db_path", None)
        )
        if effective_ledger is None:
            raise ReservationUnavailable("native monitor unavailable")
        self.store = ReservationStore(
            self.config.audit_db_path,
            effective_ledger,
            history_seconds=self.config.reservation_history_seconds,
            max_records=self.config.reservation_max_records,
            accounting_basis=self.config.accounting_basis,
        )
        self.coverage_id = self.store.begin_request(
            self.session_id, self.owner_id, self.config.rolling_caps_window_seconds
        )

    @property
    def preflight_config(self):
        # The final provider body receives the durable rolling check. Early
        # TPK/pending/context policy still runs, without a second local hold.
        return replace(self.config, rolling_caps_enabled=False)

    def admit(self, *args: Any, **kwargs: Any) -> GuardOutcome | None:
        """Reserve this request, or return the refusal of a limit."""
        return self._admit(*args, **kwargs)

    def preview_admit(self, *args: Any, **kwargs: Any) -> GuardOutcome | None:
        """The refusal that :meth:`admit` would give. Reserves nothing."""
        return self._admit(*args, **kwargs, preview=True)

    def _admit(
        self,
        body: bytes,
        model: str,
        request_id: str,
        headers,
        *,
        precomputed_estimate=None,
        precomputed_decision=None,
        prior_count: int | None = None,
        preview: bool = False,
    ) -> GuardOutcome | None:
        """Apply the hard limits to the body that is sent and reserve its cost.

        Without a reservation store only the hard limits apply. The handler
        asks for them then if a replaced ``evaluate`` decided the request.
        A refusal is returned. A preview reserves nothing.
        """
        if self.store is not None and self.config.has_user_limit(
            tagged=bool(self.agent_id), rolling_only=True
        ):
            from . import _unmeasured_outcome
            from .session_state import require_recording

            try:
                require_recording()
            except Exception as exc:
                return _unmeasured_outcome("the rolling caps (rolling_caps)", exc)
        from tokenpak.proxy.request_pipeline import _resolve_agent_id, _resolve_session_id

        if self.store is not None and (
            _resolve_session_id(headers, "") != self.session_id
            or _resolve_agent_id(headers) != self.agent_id
        ):
            raise ValueError("forward attribution changed during preflight")
        from ._context_window import _reservation_window, get_model_max_context
        from ._gemini import guard_view
        from .block_response import hard_block
        from .estimator import answer_count, estimate
        from .policy import decide, load_config
        from .usage_anchor import project_or_none

        config = self.config if self.store is not None else load_config()
        if not config.enabled:
            return None
        if precomputed_estimate is not None:
            est = precomputed_estimate
        else:
            prior_count = None
            try:
                # The same projection as the question to the user, so an approved
                # request is not refused here for an estimate that is out of date.
                projection = project_or_none(body, model, self.session_id)
                prior_count = projection.counted_tokens if projection else None
                est = (
                    estimate(body, model, projection=projection)
                    if projection
                    else estimate(body, model)
                )
            except Exception:
                if config.accounting_basis == "provider_tokens":
                    raise ReservationUnavailable(
                        "provider-token admission requires a measurable request"
                    ) from None
                # Preserve the estimator's explicit passthrough exception. The
                # send is still persisted as unmeasurable coverage, never zero.
                return None
        if precomputed_decision is not None:
            decision = precomputed_decision
        else:
            decision = decide(est, config, model_max_context_tokens=get_model_max_context(model))
        if decision.decision == "hard_block":
            return GuardOutcome(
                kind="hard_block",
                response_body=hard_block(decision, prior_count=prior_count),
                http_status=402,
                decision=decision,
            )
        if self.store is None:
            return None
        payload = guard_view(shared_json.read(body))
        declared = [
            payload[k]
            for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
            if k in payload
        ]
        if (
            any(type(value) is not int or value <= 0 for value in declared)
            or len(set(declared)) > 1
        ):
            raise ValueError("ambiguous or invalid output-token limit")
        context = _reservation_window(model)
        output = pessimistic_output_reservation(
            declared[0] if declared else None, context, est.projected_input_tokens
        ) * answer_count(payload)
        # A replaced evaluate can bring an estimate of its own type.
        largest = getattr(est, "_largest", ())
        if largest:  # A batch. Its limits are in the requests.
            output = max(output, est.projected_output_tokens)
        # Bound the projection against every known token-rate band, including
        # long-context and one-hour writes. Assigned tier/region and extra fees
        # may still be unknown; this is a projection, not a billed-cost bound.
        # A predicted cache hit must never lower the pending reservation.
        from tokenpak.models import get_pricing

        pricing = get_pricing(model)
        batch_pricing = [get_pricing(name) for name in {one.model for one in largest}]
        whole = getattr(est, "_whole", None) or est
        input_rate = max(est.rates["input"], whole.rates["input"])
        output_rate = max(est.rates["output"], whole.rates["output"])
        for priced in (pricing, *batch_pricing):
            for rates in (priced, *priced.rate_bands) if priced is not None else ():
                input_rate = max(
                    input_rate,
                    rates.input_per_mtok,
                    rates.cache_write_per_mtok or 0,
                    rates.cache_read_per_mtok or 0,
                )
                output_rate = max(output_rate, rates.output_per_mtok)
        reserved_input = est.projected_input_tokens
        if self.config.accounting_basis == "provider_tokens":
            if (
                type(context) is not int
                or context <= 0
                or not declared
                or pricing is None
                or input_rate <= 0
                or output_rate <= 0
            ):
                raise ReservationUnavailable(
                    "provider-token admission requires a known context, rates and explicit output bound"
                )
            # A full context bound avoids treating the character heuristic as
            # a maximum actual token count. The cost stays only a projection.
            reserved_input = context
        projection = Projection(
            _usd(_micros(_cost((reserved_input, input_rate), (output, output_rate)))),
            reserved_input,
            output,
            reserved_input,
        )
        caps = RollingCapsConfig(
            enabled=self.config.rolling_caps_enabled,
            window_seconds=self.config.rolling_caps_window_seconds,
            **{
                key.removeprefix("rolling_caps_"): value
                for key, value in asdict(self.config).items()
                if key.startswith("rolling_caps_per_")
            },
        )
        ref, breach = self.store.reserve(
            session_id=self.session_id,
            agent_id=self.agent_id,
            owner_instance_id=self.owner_id,
            request_id=request_id,
            projection=projection,
            caps=caps,
            ttl_seconds=self.config.reservation_ttl_seconds,
            preview=preview,
        )
        if not preview:
            self.ref = ref
        if breach:
            for_input = reserved_input
            if breach.cap_dimension.endswith("cost_usd"):
                for_input = _usd(_micros(_cost((reserved_input, input_rate))))
            payload = {
                "error": {
                    "type": "tokenpak_spend_guard_reservation_blocked",
                    "message": "Concurrent reserved and recorded usage would exceed the configured cap.\n"
                    + _explain.reservation_help(
                        breach,
                        for_input,
                        # In a batch, the output has a lower bound.
                        limited=None if largest else bool(declared),
                        # Less input can leave more room for the output.
                        smaller=self.config.accounting_basis != "provider_tokens"
                        and (
                            bool(declared)
                            or output
                            >= pessimistic_output_reservation(None, None, 0) * answer_count(payload)
                        ),
                    ),
                    **asdict(breach),
                    "retryable": True,
                    "approval_prompt_available": False,
                }
            }
            if prior_count is None:
                prior_count = getattr(precomputed_decision, "_measured", None)
            return GuardOutcome(
                kind="block",
                response_body=_explain.describe_rolling_cap(
                    json.dumps(payload, allow_nan=False).encode(),
                    breach,
                    est,
                    measured=prior_count,
                    cfg=self.config,
                    reserved=(reserved_input, output),
                ),
                http_status=402,
                audit_event="reservation_block",
            )
        return None

    def before_send(self, *, body=None, url=None, headers=None) -> None:
        # A request is sent again only after sends that did not reach the provider
        # or that it refused (see UpstreamRetryPolicy).
        self.unreached = self.attempts
        from .serving_basis import check_environment

        check_environment(self.serving_basis)
        self.price = None
        if self.store is not None:
            from .request_workload import observe_request

            self.workload = observe_request(body, url, headers)
            if self.config.accounting_basis == "provider_tokens":
                if self.attempts:
                    raise ReservationUnavailable(
                        "provider-token accounting does not permit automatic retries"
                    )
                from .request_tokens import observe_request as observe_tokens

                self.tokens = observe_tokens(
                    body, url, headers, credential_kind=self.credential_kind
                )
                if self.ref is None or self.tokens.token_reason_codes != ("response_unavailable",):
                    raise ReservationUnavailable(
                        "final forwarding is unsupported for provider-token accounting"
                    )
            self.store.attempted_send(self.coverage_id, self.ref, workload=self.workload)
            if self.tokens is not None:
                self.store.record_tokens(self.coverage_id, self.tokens)
        self.attempts += 1

    def send_failed(self, exc: BaseException, answer=None) -> None:
        """Count an attempt for which the provider certainly did no work.

        *answer* is the answer to this attempt that had begun.
        """
        if _was_not_processed(exc, answer):
            self.unreached += 1
        # A refusal of the provider is no such case: it got the request.
        if answer is None and isinstance(exc, _NOT_SENT_EXCEPTIONS):
            self.unsent += 1

    def release_refused(self) -> None:
        """End the holds of a request that the provider refused and that gets no usage row."""
        self.unreached = self.attempts
        self.finish()

    def release_unsent_ticket(self) -> None:
        """Drop the in-flight spend of a request that the provider never took.

        After any other attempt the provider may have charged the request. Its
        ticket then waits for the usage row, or for the time limit.
        """
        if self.admission_ticket is not None and self.attempts <= self.unreached:
            from .rolling_caps import settle_pending_spend

            settle_pending_spend(self.admission_ticket)
            self.admission_ticket = None

    def record_response(self, raw: bytes, *, streaming: bool, complete: bool, status: int) -> None:
        if self.store is None or self.workload is None:
            return
        from .request_workload import observe_response

        # A failed metadata write leaves the original request-only observation
        # unavailable. It must not prevent the ordinary usage row being logged.
        try:
            observed = observe_response(
                self.workload, raw, streaming=streaming, complete=complete, status=status
            )
            self.store.record_workload(self.coverage_id, observed)
            self.workload = observed
            if self.tokens is not None:
                from .request_tokens import observe_response as observe_tokens_response

                tokens = observe_tokens_response(
                    self.tokens, raw, streaming=streaming, complete=complete, status=status
                )
                self.store.record_tokens(self.coverage_id, tokens)
                self.tokens = tokens
        except Exception:
            _log.warning("request workload observation remains unavailable", exc_info=True)

    def price_usage(self, cost_observation: dict, *, model: str):
        """Return a price only when it binds the exact normalized ledger counts."""
        self.price = None
        if (
            self.config.accounting_basis == "provider_tokens"
            or not self.ref
            or self.attempts != 1
            or self.workload is None
        ):
            return None
        if cost_observation["cost_basis"] != "provider_usage_rate_estimate":
            return None
        from .request_pricing import price_request

        try:
            price = price_request(self.workload)
            price.require_row(
                model=model,
                cost=price.cost_usd,
                **{
                    key: cost_observation[key]
                    for key in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_creation_tokens",
                    )
                },
            )
            self.price = price
        except (ValueError, TypeError, OverflowError):
            # Preserve ordinary scalar telemetry with no receipt. The guard
            # snapshot rejects unpriced rows.
            return None
        return price

    def complete_usage(
        self, cost_observation: dict, provider_usage: dict, *, response_complete: bool = True
    ) -> bool:
        return bool(
            self.config.accounting_basis == "priced_usage"
            and self.ref
            and response_complete
            and self.attempts == 1
            and cost_observation["cost_basis"] == "provider_usage_rate_estimate"
            and cost_observation["pricing_source"] in ("seed", "discovered")
            and provider_usage["provider_usage_source"] == "provider_usage_object"
            and provider_usage["provider_cache_read_tokens"] is not None
            and provider_usage["provider_cache_creation_tokens"] is not None
        )

    def complete_token_usage(self, provider_usage: dict, *, response_complete: bool) -> bool:
        if not (
            self.config.accounting_basis == "provider_tokens"
            and self.ref
            and self.attempts == 1
            and response_complete
            and self.tokens is not None
            and self.tokens.token_usage_complete
        ):
            return False
        if provider_usage.get("provider_usage_source") != "provider_usage_object":
            return False
        return all(
            type(provider_usage.get(key)) is int and provider_usage[key] == expected
            for key, expected in (
                ("provider_input_tokens", self.tokens.uncached_input_tokens),
                ("provider_output_tokens", self.tokens.output_tokens),
                ("provider_cache_read_tokens", self.tokens.cache_read_tokens),
                ("provider_cache_creation_tokens", self.tokens.cache_creation_tokens),
            )
        )

    def record_credential_kind(self, platform: str, kind: str) -> None:
        """Receive only router-owned enums; never a credential or client claim."""
        self.credential_kind = (
            kind if platform == "anthropic" and kind in ("oauth", "api_key") else None
        )

    @staticmethod
    def stream_completed(sse_bytes: bytes) -> bool:
        from tokenpak.proxy.streaming import iter_sse_events

        # The currently supported complete accounting path requires a native
        # terminal event. A start-event usage object is not a final response.
        return any(
            isinstance(event, dict) and event.get("type") in ("message_stop", "response.completed")
            for event in iter_sse_events(sse_bytes)
        )

    def finish(self) -> None:
        # Idempotent: a refusal finishes the request before it is written, and
        # the handler finishes it again when the request ends. A failed attempt
        # stays unfinished so that the later call retries it.
        self.release_unsent_ticket()
        if self.store is None or self._finished:
            return
        try:
            strict = self.config.accounting_basis == "provider_tokens"
            if self.ref is not None and self.attempts <= (0 if strict else self.unreached):
                self.store.release_unsent(self.ref)
            if self.attempts and self.attempts == self.unsent and not strict:
                # No usage row can follow. The count goes down only when it is that of
                # this request, else the row stays unresolved.
                self.store._update_coverage(
                    "UPDATE budget_guard_coverage SET state='unsent', attempts=0, ended_at=? "
                    "WHERE attempts=? AND coverage_id=? AND ledger_key=?",
                    self.coverage_id,
                    (time.time(), self.attempts),
                )
            else:
                self.store.finish_request(self.coverage_id)
            self._finished = True
        except Exception:
            # The durable preflight/hold remains unresolved. Never convert a
            # cleanup failure into a successful accounting observation.
            _log.warning("request accounting cleanup remains unresolved", exc_info=True)
