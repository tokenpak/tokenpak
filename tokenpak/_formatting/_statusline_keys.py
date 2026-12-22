# SPDX-License-Identifier: Apache-2.0
"""Cross-platform raw key reader and pure state machine for ``tokenpak statusline``.

Handles Windows ``msvcrt.getwch()`` extended keys and POSIX ``termios`` raw mode
with a bounded Escape-sequence timeout so a lone ``Esc`` cancels immediately
without blocking, and restores terminal attributes unconditionally in ``finally``.
"""

from __future__ import annotations

import os
import select
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

__all__: list[str] = []

# Pure picker actions produced by key decoding.
UP = "up"
DOWN = "down"
TOGGLE = "toggle"
MOVE_UP = "move_up"
MOVE_DOWN = "move_down"
CYCLE_MODE = "cycle_mode"
CYCLE_PRESET = "cycle_preset"
SAVE = "save"
CANCEL = "cancel"
NOOP = "noop"

_POSIX_ESC_TIMEOUT_SECONDS = 0.04


def decode_windows_key(first: str, read_next: Callable[[], str]) -> str:
    """Decode a key returned by ``msvcrt.getwch()`` into a picker action."""
    if not first:
        return CANCEL
    if first in ("\x00", "\xe0"):
        code = read_next()
        return {
            "H": UP,  # Up arrow
            "P": DOWN,  # Down arrow
            "K": MOVE_UP,  # Left arrow
            "M": MOVE_DOWN,  # Right arrow
            "\x8d": MOVE_UP,  # Ctrl+Up
            "\x91": MOVE_DOWN,  # Ctrl+Down
        }.get(code, NOOP)
    return decode_plain_char(first)


def decode_posix_escape(read_byte: Callable[[float], bytes]) -> str:
    """Decode an Escape byte on POSIX using a bounded timeout for CSI sequences."""
    nxt = read_byte(_POSIX_ESC_TIMEOUT_SECONDS)
    if not nxt:
        return CANCEL
    if nxt != b"[":
        return CANCEL
    seq = bytearray()
    for _ in range(8):
        ch = read_byte(_POSIX_ESC_TIMEOUT_SECONDS)
        if not ch:
            break
        seq.extend(ch)
        if 0x40 <= ch[0] <= 0x7E:
            break
    decoded = seq.decode("ascii", errors="ignore")
    return {
        "A": UP,
        "B": DOWN,
        "D": MOVE_UP,
        "C": MOVE_DOWN,
        "1;2A": MOVE_UP,  # Shift+Up
        "1;2B": MOVE_DOWN,  # Shift+Down
        "1;2D": MOVE_UP,  # Shift+Left
        "1;2C": MOVE_DOWN,  # Shift+Right
    }.get(decoded, NOOP)


def decode_plain_char(ch: str) -> str:
    """Decode an ordinary single character into a picker action."""
    if ch in ("\x03", "\x04", "q", "Q"):
        return CANCEL
    if ch == "\x1b":
        return CANCEL
    if ch in ("\r", "\n"):
        return SAVE
    if ch == " ":
        return TOGGLE
    if ch in ("k", "K"):
        return UP
    if ch in ("j", "J"):
        return DOWN
    if ch in ("u", "U"):
        return MOVE_UP
    if ch in ("d", "D"):
        return MOVE_DOWN
    if ch in ("m", "M"):
        return CYCLE_MODE
    if ch in ("p", "P"):
        return CYCLE_PRESET
    return NOOP


def read_key_action() -> str:
    """Read one key press from stdin and map it to a picker action."""
    if os.name == "nt":
        import msvcrt

        first = msvcrt.getwch()
        return decode_windows_key(first, msvcrt.getwch)

    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)

        def _read_timeout(timeout: float) -> bytes:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                return b""
            return os.read(fd, 1)

        raw = os.read(fd, 1)
        if not raw:
            return CANCEL
        if raw == b"\x1b":
            return decode_posix_escape(_read_timeout)
        return decode_plain_char(raw.decode("utf-8", errors="ignore"))
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


@dataclass
class PickerState:
    """Pure mutable state for the interactive statusline widget picker."""

    order: list[str]
    enabled: set[str]
    modes: dict[str, str]
    can_alert: Mapping[str, bool]
    presets: Mapping[str, tuple[str, ...]]
    default_modes: Mapping[str, str] = field(default_factory=dict)
    preset_names: tuple[str, ...] = field(default_factory=tuple)
    cursor: int = 0
    preset_index: int = -1
    status_note: str = ""
    modified: bool = False
    saved: bool = False
    cancelled: bool = False

    def __post_init__(self) -> None:
        if not self.preset_names:
            self.preset_names = tuple(self.presets.keys())
        if self.order:
            self.cursor = max(0, min(self.cursor, len(self.order) - 1))
        else:
            self.cursor = 0

    @property
    def current_id(self) -> str | None:
        if 0 <= self.cursor < len(self.order):
            return self.order[self.cursor]
        return None

    def active_items(self) -> list[str]:
        return [wid for wid in self.order if wid in self.enabled]

    def active_modes(self) -> dict[str, str]:
        return {
            wid: mode
            for wid, mode in self.modes.items()
            if wid in self.can_alert and self.can_alert[wid] and mode in ("always", "alert")
        }


def make_picker_state(
    all_widget_ids: Iterable[str],
    enabled_items: Iterable[str],
    modes: Mapping[str, str],
    can_alert: Mapping[str, bool],
    presets: Mapping[str, tuple[str, ...]],
    default_modes: Mapping[str, str] | None = None,
) -> PickerState:
    """Build initial picker state placing currently enabled items first in their order."""
    all_ids = list(all_widget_ids)
    all_set = set(all_ids)
    enabled_ordered = [wid for wid in enabled_items if wid in all_set]
    enabled_set = set(enabled_ordered)
    remaining = [wid for wid in all_ids if wid not in enabled_set]
    return PickerState(
        order=[*enabled_ordered, *remaining],
        enabled=enabled_set,
        modes=dict(modes),
        can_alert=dict(can_alert),
        presets=dict(presets),
        default_modes=dict(default_modes or {}),
    )


def apply_action(state: PickerState, action: str) -> PickerState:
    """Apply one decoded picker action to *state* in place and return *state*."""
    if action == CANCEL:
        state.cancelled = True
        return state
    if action == SAVE:
        state.saved = True
        return state
    if not state.order:
        return state

    if action == UP:
        state.cursor = (state.cursor - 1) % len(state.order)
        state.status_note = ""
    elif action == DOWN:
        state.cursor = (state.cursor + 1) % len(state.order)
        state.status_note = ""
    elif action == TOGGLE:
        wid = state.current_id
        if wid is not None:
            if wid in state.enabled:
                state.enabled.remove(wid)
                state.status_note = f"Disabled {wid}"
            else:
                state.enabled.add(wid)
                state.status_note = f"Enabled {wid}"
            state.modified = True
    elif action == MOVE_UP:
        if state.cursor > 0:
            i = state.cursor
            state.order[i - 1], state.order[i] = state.order[i], state.order[i - 1]
            state.cursor = i - 1
            state.status_note = f"Moved {state.order[state.cursor]} up"
            state.modified = True
    elif action == MOVE_DOWN:
        if state.cursor < len(state.order) - 1:
            i = state.cursor
            state.order[i + 1], state.order[i] = state.order[i], state.order[i + 1]
            state.cursor = i + 1
            state.status_note = f"Moved {state.order[state.cursor]} down"
            state.modified = True
    elif action == CYCLE_MODE:
        wid = state.current_id
        if wid is not None:
            if state.can_alert.get(wid, False):
                default_mode = state.default_modes.get(wid, "always")
                cur = state.modes.get(wid, default_mode)
                nxt = "alert" if cur == "always" else "always"
                state.modes[wid] = nxt
                state.status_note = f"{wid}: mode -> {nxt}"
                state.modified = True
            else:
                state.status_note = f"{wid}: always-only widget"
    elif action == CYCLE_PRESET and state.preset_names:
        state.preset_index = (state.preset_index + 1) % len(state.preset_names)
        preset_name = state.preset_names[state.preset_index]
        preset_items = list(state.presets[preset_name])
        preset_set = set(preset_items)
        rest = [wid for wid in state.order if wid not in preset_set]
        state.order = [*preset_items, *rest]
        state.enabled = preset_set
        state.cursor = 0
        state.status_note = f"Preset: {preset_name}"
        state.modified = True
    return state
