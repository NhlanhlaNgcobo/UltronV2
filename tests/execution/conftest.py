"""Session-runtime tests drive many simulated minutes; they use
synchronous=NORMAL for speed (production keeps FULL)."""

import pytest


@pytest.fixture(autouse=True)
def _fast_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ULTRON_SQLITE_SYNCHRONOUS", "NORMAL")
