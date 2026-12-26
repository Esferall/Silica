"""Focus session group runtime, per-session debouncing, and sharing scope resolution."""

from .debouncer import BARE_IMAGE_MIN_WAIT, BATCH_LIMIT, MENTION_LIMIT, QUIET_THRESHOLD, WAIT_PROFILES, MessageDebouncer, WaitTimes
from .group_manager import FocusBatch, FocusGroupRuntime, FocusManager
from .sharing import SharingGroupResolver, rule_matches

__all__ = [
    "BARE_IMAGE_MIN_WAIT",
    "BATCH_LIMIT",
    "FocusBatch",
    "FocusGroupRuntime",
    "FocusManager",
    "MENTION_LIMIT",
    "MessageDebouncer",
    "QUIET_THRESHOLD",
    "SharingGroupResolver",
    "WAIT_PROFILES",
    "WaitTimes",
    "rule_matches",
]
