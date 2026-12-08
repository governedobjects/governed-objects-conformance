# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Shared setup for the property tests. Hypothesis is a test-only dependency
(``tests/requirements-test.txt``); without it the property tests are skipped, and the
runner never needs it.

``HYPOTHESIS_PROFILE=deep`` runs many more examples; ``evidence`` stops at the first
failing example without minimizing it. ``REQUIRE_HYPOTHESIS=1`` turns a
missing Hypothesis into an error, for automated runs."""

from __future__ import annotations

import atexit
import functools
import os
import tempfile
import unittest
from pathlib import Path

try:
    import hypothesis
except ImportError as exc:
    if os.environ.get("REQUIRE_HYPOTHESIS"):
        raise
    raise unittest.SkipTest(f"Hypothesis is not installed (tests/requirements-test.txt): {exc}") from None

from hypothesis import HealthCheck, Phase, settings
from hypothesis.configuration import set_hypothesis_home_dir

from runner.d22 import work

# Nothing is written into the suite tree.
_home = tempfile.TemporaryDirectory()
atexit.register(_home.cleanup)
set_hypothesis_home_dir(Path(_home.name))

PROFILE = os.environ.get("HYPOTHESIS_PROFILE", "default")


def profile(default: int, deep: int) -> settings:
    """The settings of one property: its example count in the short and the deep profile."""
    extra = {"phases": (Phase.explicit, Phase.generate), "report_multiple_bugs": False} if PROFILE == "evidence" else {}
    return settings(
        **extra,
        max_examples=deep if PROFILE == "deep" else default,
        derandomize=PROFILE != "deep",
        database=None,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        print_blob=True,
    )


def fresh_budget(test):
    """Give each example the whole work budget, as the runner gives each scenario. For a test
    that calls the checks directly; it goes below ``@given``. Nothing is left spent for the
    test that runs next."""

    @functools.wraps(test)
    def each(*args, **kwargs):
        work.reset()
        try:
            return test(*args, **kwargs)
        finally:
            work.reset()

    return each


__all__ = ["PROFILE", "fresh_budget", "profile", "hypothesis"]
