# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""A budget for the checks whose cost can grow faster than the responses they examine.

Work is counted in operations, never in time, so that a run or a bundle is accepted or
refused alike on every machine. Each scenario starts with the whole budget, and so does each
message that bundle verification matches against a redacted one. A unit is roughly a few
nanoseconds of the work it counts."""

from __future__ import annotations

# Units for one scenario.
WORK_LIMIT = 20_000_000

_spent = 0
_peak = 0


class WorkLimitExceeded(Exception):
    def __init__(self) -> None:
        super().__init__(f"checking needs more than the work limit of {WORK_LIMIT} units")


def reset() -> None:
    global _spent
    _spent = 0


def charge(units: int) -> None:
    """Count work about to be done. Raises once the budget is used up."""
    global _spent, _peak
    _spent += units
    _peak = max(_peak, _spent)
    if _spent > WORK_LIMIT:
        raise WorkLimitExceeded


def spent() -> int:
    return _spent


def peak() -> int:
    """The most any one budget has used since ``reset_peak``, to measure headroom."""
    return _peak


def reset_peak() -> None:
    global _peak
    _peak = 0
