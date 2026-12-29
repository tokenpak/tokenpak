# SPDX-License-Identifier: Apache-2.0
"""Alert channel registry — loads configured delivery channels and dispatches alerts.

Channels are read from ~/.tokenpak/config.yaml under the key:

    alerts:
      channels:
        - type: webhook
          url: https://...
        - type: slack
          webhook: https://hooks.slack.com/...
        - type: telegram
          bot_token: <token>
          chat_id: <chat_id>
        - type: email
          smtp_host: smtp.example.com
          smtp_port: 587
          smtp_user: user@example.com
          smtp_pass: secret
          to: alerts@example.com

If no config file is present, a single channel may be selected via env vars:

    TOKENPAK_ALERT_CHANNEL=telegram  (or email / slack / webhook)

    For telegram: TOKENPAK_TELEGRAM_BOT_TOKEN, TOKENPAK_TELEGRAM_CHAT_ID
    For email:    TOKENPAK_SMTP_HOST, TOKENPAK_SMTP_PORT, TOKENPAK_SMTP_USER,
                  TOKENPAK_SMTP_PASS, TOKENPAK_ALERT_EMAIL_TO
    For slack:    TOKENPAK_SLACK_WEBHOOK
    For webhook:  TOKENPAK_WEBHOOK_URL
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, cast

logger = logging.getLogger(__name__)


def _load_channel_configs() -> list[dict[str, Any]]:
    """Load channel configs from the TokenPak configuration file.

    Falls back to env-var-based channel selection when no file config exists.
    """
    from tokenpak.core.config_loader import config_read_path, read_file

    config_path = config_read_path()
    if config_path.exists():
        try:
            alerts = read_file(config_path).get("alerts")
            channels = alerts.get("channels") if isinstance(alerts, dict) else None
            if channels:
                return cast(list[dict[str, Any]], channels)
        except (OSError, ValueError) as exc:
            logger.debug("failed to load channel config from %s: %s", config_path, exc)

    # Env-var fallback — single channel selected by TOKENPAK_ALERT_CHANNEL
    channel_type = os.environ.get("TOKENPAK_ALERT_CHANNEL", "")
    if channel_type == "telegram":
        token = os.environ.get("TOKENPAK_TELEGRAM_BOT_TOKEN", "")
        chat_id = os.environ.get("TOKENPAK_TELEGRAM_CHAT_ID", "")
        if token and chat_id:
            return [{"type": "telegram", "bot_token": token, "chat_id": chat_id}]
    elif channel_type == "email":
        smtp_host = os.environ.get("TOKENPAK_SMTP_HOST", "")
        to_addr = os.environ.get("TOKENPAK_ALERT_EMAIL_TO", "")
        if smtp_host and to_addr:
            return [
                {
                    "type": "email",
                    "smtp_host": smtp_host,
                    "smtp_port": int(os.environ.get("TOKENPAK_SMTP_PORT", "587")),
                    "smtp_user": os.environ.get("TOKENPAK_SMTP_USER", ""),
                    "smtp_pass": os.environ.get("TOKENPAK_SMTP_PASS", ""),
                    "to": to_addr,
                }
            ]
    elif channel_type == "slack":
        webhook_url = os.environ.get("TOKENPAK_SLACK_WEBHOOK", "")
        if webhook_url:
            return [{"type": "slack", "webhook": webhook_url}]
    elif channel_type == "webhook":
        url = os.environ.get("TOKENPAK_WEBHOOK_URL", "")
        if url:
            return [{"type": "webhook", "url": url}]

    return []


def _failure(exc: BaseException) -> str:
    """Why a sending failed. The text of an error can have the address or the token in it."""
    for name, field in (("HTTP", "code"), ("SMTP", "smtp_code")):
        if isinstance(code := getattr(exc, field, None), int):
            return f"{name} {code}"
    reason = getattr(exc, "reason", None)
    return type(reason if isinstance(reason, BaseException) else exc).__name__


def _send(ch: Any, event: str, severity: str, message: str, extra: dict[str, Any]) -> bool:
    """Send to one configured channel; ``False`` also when its settings are not complete."""
    from . import email as email_channel
    from . import slack, telegram, webhook

    if not isinstance(ch, dict):
        return False
    ch_type = ch.get("type")
    if ch_type == "webhook":
        url = ch.get("url", "")
        if url:
            return webhook.deliver(url, event, severity, message, **extra)
    elif ch_type == "slack":
        webhook_url = ch.get("webhook", "")
        if webhook_url:
            return slack.deliver(webhook_url, event, severity, message, **extra)
    elif ch_type == "telegram":
        token = ch.get("bot_token", "")
        chat_id = ch.get("chat_id", "")
        if token and chat_id:
            return telegram.deliver(token, chat_id, event, severity, message, **extra)
    elif ch_type == "email":
        smtp_host = ch.get("smtp_host", "")
        to_addr = ch.get("to", "")
        if smtp_host and to_addr:
            return email_channel.deliver(
                smtp_host,
                int(ch.get("smtp_port", 587)),
                to_addr,
                event,
                severity,
                message,
                smtp_user=ch.get("smtp_user", ""),
                smtp_pass=ch.get("smtp_pass", ""),
                from_addr=ch.get("from", ""),
                **extra,
            )
    else:
        logger.debug("unknown channel type: %s", ch_type)
    return False


class _Delivery:
    """One alert on its way to one channel, in a daemon thread of its own."""

    def __init__(self, number: int, ch: Any, *alert: Any) -> None:
        kind = ch.get("type") if isinstance(ch, dict) else None
        known = kind if kind in ("webhook", "slack", "telegram", "email") else "unknown type"
        self.name = f"channel {number} ({known})"
        self.sent: bool | None = None  # None while it runs.
        self.thread = threading.Thread(
            target=self._run, args=(ch, *alert), daemon=True, name="tokenpak-alert-dispatch"
        )
        self.thread.start()

    def _run(self, ch: Any, *alert: Any) -> None:
        try:
            self.sent = bool(_send(ch, *alert))
        except Exception as exc:  # noqa: BLE001
            self.sent = False
            logger.warning("channel dispatch error (%s): %s", self.name, _failure(exc))


def dispatch(event: str, severity: str, message: str, **extra: Any) -> list[_Delivery]:
    """Fire-and-forget delivery to all configured channels.

    Each channel has a daemon thread, so delivery never blocks the caller and a dead channel
    does not hold up the next one. A program that ends at once must wait for the result.
    """
    configured: Any = _load_channel_configs()
    if not isinstance(configured, list):
        configured = [configured]
    return [
        _Delivery(number, ch, event, severity, message, extra)
        for number, ch in enumerate(configured, 1)
    ]


#: Three attempts without an answer take 18 seconds (webhook, Slack, Telegram).
_WAIT_SECONDS = 20.0


def _wait(deliveries: list[_Delivery]) -> list[str]:
    """Wait for *deliveries*, together at most ``_WAIT_SECONDS``, and name those that failed."""
    end = time.monotonic() + _WAIT_SECONDS
    for delivery in deliveries:
        delivery.thread.join(max(0.0, end - time.monotonic()))
    failed = [
        f"{d.name}: " + ("no result in time" if d.sent is None else "not delivered")
        for d in deliveries
        if not d.sent
    ]
    return list(dict.fromkeys(failed))


# Alias for backwards-compatibility with tests that import dispatch_alert
dispatch_alert = dispatch

__all__ = ["email", "slack", "telegram", "webhook", "dispatch", "dispatch_alert"]
