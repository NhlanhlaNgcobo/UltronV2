"""Fixtures for the money-domain tests (WP-A)."""

import pytest

from money_helpers import Market  # type: ignore[import-not-found]


@pytest.fixture
def market() -> Market:
    return Market()
