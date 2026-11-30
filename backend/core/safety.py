"""Build-level safety switches.

Live trading is **hard-disabled** in this build. There is deliberately no
environment variable, config flag or API call that flips
:data:`LIVE_TRADING_ENABLED`; enabling Live is spec implementation-sequence
step 13 and requires a code change, review and the broker/budget/model checks
described in docs/ARCHITECTURE.md.

Every code path that could reach a live venue must call
:func:`assert_mode_permitted` / :func:`assert_environment_permitted`.
"""

from __future__ import annotations

from typing import Final

from backend.core.enums import BrokerEnvironment, Mode
from backend.core.errors import LiveTradingDisabledError

__all__ = [
    "LIVE_TRADING_ENABLED",
    "PERMITTED_MODES",
    "PERMITTED_ENVIRONMENTS",
    "assert_mode_permitted",
    "assert_environment_permitted",
    "MODE_ENVIRONMENT",
    "EXECUTION_ENVIRONMENT",
    "ACCOUNT_ENVIRONMENTS_FOR_MODE",
    "account_environment_permitted",
    "SIMULATOR_ONLY_MODES",
    "OPERATIONAL_MODES",
    "assert_execution_route",
]

LIVE_TRADING_ENABLED: Final[bool] = False

PERMITTED_MODES: Final[frozenset[Mode]] = frozenset({Mode.PAPER, Mode.BROKER_DEMO, Mode.RESEARCH_SIMULATION})
#: Modes whose orders may only ever reach the built-in simulator.
SIMULATOR_ONLY_MODES: Final[frozenset[Mode]] = frozenset({Mode.PAPER, Mode.RESEARCH_SIMULATION})
#: Modes whose entries are gated by approved validation evidence (v1.3 section 3).
#: RESEARCH_SIMULATION is deliberately excluded: it may run unvalidated
#: hypotheses, on the simulator only, labelled everywhere.
OPERATIONAL_MODES: Final[frozenset[Mode]] = frozenset({Mode.PAPER, Mode.BROKER_DEMO, Mode.LIVE})
PERMITTED_ENVIRONMENTS: Final[frozenset[BrokerEnvironment]] = frozenset(
    {BrokerEnvironment.SIMULATED, BrokerEnvironment.DEMO}
)

#: The only environment each mode may **execute orders** against. PAPER always
#: executes on the built-in simulator, even when the selected account is a
#: broker DEMO account used as the source of instrument specs and quotes.
EXECUTION_ENVIRONMENT: Final[dict[Mode, BrokerEnvironment]] = {
    Mode.PAPER: BrokerEnvironment.SIMULATED,
    Mode.BROKER_DEMO: BrokerEnvironment.DEMO,
    Mode.LIVE: BrokerEnvironment.LIVE,
    Mode.RESEARCH_SIMULATION: BrokerEnvironment.SIMULATED,
}
#: Backwards-compatible name: the execution environment of a mode.
MODE_ENVIRONMENT: Final[dict[Mode, BrokerEnvironment]] = EXECUTION_ENVIRONMENT

#: Environments the *selected account* (the market-data / instrument-spec
#: source, spec section 4 step 2) may belong to for each mode. This is what
#: preflight's ``ACCOUNT_ENVIRONMENT_MISMATCH`` check compares against
#: (acceptance test 3):
#:
#: * PAPER: a simulated account (provider SIMULATED) **or** a broker DEMO
#:   account whose specs/quotes are read only - orders still go to the
#:   simulator. A LIVE account is never allowed, not even read-only.
#: * BROKER_DEMO: a DEMO account only.
#: * LIVE: disabled in this build regardless of this table.
ACCOUNT_ENVIRONMENTS_FOR_MODE: Final[dict[Mode, frozenset[BrokerEnvironment]]] = {
    Mode.PAPER: frozenset({BrokerEnvironment.SIMULATED, BrokerEnvironment.DEMO}),
    Mode.BROKER_DEMO: frozenset({BrokerEnvironment.DEMO}),
    Mode.LIVE: frozenset({BrokerEnvironment.LIVE}),
    Mode.RESEARCH_SIMULATION: frozenset({BrokerEnvironment.SIMULATED, BrokerEnvironment.DEMO}),
}


def account_environment_permitted(mode: Mode, account_env: BrokerEnvironment) -> bool:
    """True if an account in ``account_env`` may back a session in ``mode``.
    Always False for LIVE while Live is disabled."""
    if not LIVE_TRADING_ENABLED and (mode is Mode.LIVE or account_env is BrokerEnvironment.LIVE):
        return False
    return account_env in ACCOUNT_ENVIRONMENTS_FOR_MODE[mode]


def assert_mode_permitted(mode: Mode) -> None:
    """Raise :class:`LiveTradingDisabledError` for any mode not permitted in this build."""
    if mode not in PERMITTED_MODES or (mode is Mode.LIVE and not LIVE_TRADING_ENABLED):
        raise LiveTradingDisabledError(f"mode {mode} is disabled in this build")


def assert_environment_permitted(env: BrokerEnvironment) -> None:
    """Raise :class:`LiveTradingDisabledError` for a live broker environment."""
    if env not in PERMITTED_ENVIRONMENTS:
        raise LiveTradingDisabledError(f"broker environment {env} is disabled in this build")


def assert_execution_route(mode: Mode, execution_environment: BrokerEnvironment) -> None:
    """Server-side route check called by the dispatcher before **every** order
    send (v1.3 scenario S13: demo credentials cannot reach the live route; a
    simulator-only mode can never reach a broker). Raises
    :class:`LiveTradingDisabledError` or ``BrokerEnvironmentError``."""
    from backend.core.errors import BrokerEnvironmentError

    assert_mode_permitted(mode)
    assert_environment_permitted(execution_environment)
    if EXECUTION_ENVIRONMENT[mode] is not execution_environment:
        raise BrokerEnvironmentError(
            f"mode {mode} may only execute on {EXECUTION_ENVIRONMENT[mode]}, not {execution_environment}"
        )
