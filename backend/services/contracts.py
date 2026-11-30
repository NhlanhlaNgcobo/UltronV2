"""Frozen cross-package service interfaces (spec section 18: shared sessions,
commands, authentication, dashboard). Each protocol names its implementer
and its callers so parallel work packages share one signature:

================================  ===================  ======================
Protocol                          Implemented by       Called by
================================  ===================  ======================
:class:`SimulatorFactory`         WP-S (paper)         WP-F AdapterRegistry
:class:`EventRouter`              WP-F (backend/app)   adapters (one handler
                                                       each), WP-D workers
:class:`ProviderConnector`        WP-E (cTrader),      WP-F composite
                                  simulation package (paper)         ``ConnectionService``
:class:`ConnectionService`        WP-F (composes the   WP-F API routes
                                  connectors)
:class:`AdapterRegistry`          WP-F (wiring), uses  session engine/preflight,
                                  connectors' adapters WP-F routes
:class:`SessionService`           session engine       API routes
================================  ===================  ======================

**Process split (revision 3.1; see ``backend/persistence/ports.py``).** The
API-side ``SessionService`` (WP-D ``backend/sessions/service.py``) validates,
authorises, audits and appends a ``ControlCommandRecord``; the worker-side
handler (WP-D ``backend/sessions/command_handler.py``) applies it under the
lease. ``dashboard``/``readiness`` read the worker-published read model.
Broker sockets exist only in the worker process.

All methods are async (they may touch the broker). None of them ever returns
or logs tokens, client secrets, authorisation codes or token-endpoint URLs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from backend.brokers.base import (
    AdapterAvailability,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerAdapter,
    BrokerEventHandler,
)
from backend.brokers.paper.policy import FillPolicy
from backend.config.schema import PreflightResult, SessionConfig
from backend.core.enums import BrokerEnvironment, MarketType, Mode, Provider
from backend.data.base import ReadOnlyMarketData
from backend.services.dto import (
    ConnectionView,
    DashboardState,
    DraftEdit,
    DraftView,
    HistoryQuery,
    HistoryResult,
    OAuthStart,
    RunningChangeView,
    SessionSummary,
    StartResult,
    SupportedCombination,
)
from backend.sessions.base import DecisionRecord, ReadinessPanel

__all__ = [
    "ProviderConnector",
    "ConnectionService",
    "AdapterRegistry",
    "SessionService",
    "PAPER_CONNECTION_ID",
    "SimulatorFactory",
    "EventRouter",
]

#: The always-present connection of the built-in simulator (provider SIMULATED).
PAPER_CONNECTION_ID = "paper"


@runtime_checkable
class ProviderConnector(Protocol):
    """Per-provider connection management (OAuth or none)."""

    provider: Provider

    def availability(self) -> AdapterAvailability: ...

    async def start_oauth(self, environment: BrokerEnvironment) -> OAuthStart:
        """Create a server-side state nonce and return the authorisation URL.
        Raises CapabilityUnavailableError for providers without OAuth (paper)
        and LiveTradingDisabledError for LIVE."""
        ...

    async def complete_oauth(self, code: str, state: str) -> ConnectionView:
        """Verify the nonce, exchange the code immediately (cTrader codes
        expire in ~1 minute), store tokens encrypted, return the connection."""
        ...

    async def list_connections(self) -> Sequence[ConnectionView]: ...

    async def adapter(self, connection_id: str) -> BrokerAdapter:
        """The single shared adapter of this connection (created on first use)."""
        ...

    async def disconnect(self, connection_id: str) -> None: ...


@runtime_checkable
class ConnectionService(Protocol):
    """Provider-dispatching facade used by the API."""

    def providers(self) -> Sequence[AdapterAvailability]: ...

    async def start_oauth(self, provider: Provider, environment: BrokerEnvironment) -> OAuthStart: ...

    async def complete_oauth(self, provider: Provider, code: str, state: str) -> ConnectionView: ...

    async def list_connections(self) -> Sequence[ConnectionView]: ...

    async def list_accounts(self, connection_id: str) -> Sequence[BrokerAccountRef]:
        """``discover_accounts`` - no implicit selection."""
        ...

    async def select_account(self, connection_id: str, account_id: str) -> BrokerAccountRef:
        """Explicit user selection; refuses non-selectable accounts."""
        ...

    async def disconnect(self, connection_id: str) -> None: ...


@runtime_checkable
class AdapterRegistry(Protocol):
    """Maps ``(provider, environment, connection_id)`` to exactly one shared
    :class:`BrokerAdapter`, and resolves the account handles a session uses."""

    async def adapter(self, provider: Provider, environment: BrokerEnvironment, connection_id: str) -> BrokerAdapter: ...

    async def account_session(
        self, provider: Provider, environment: BrokerEnvironment, connection_id: str, account_id: str
    ) -> BrokerAccountSession:
        """Handle of the selected account (market data, instrument specs and,
        in BROKER_DEMO, execution)."""
        ...

    async def execution_session(self, session_id: str, config: SessionConfig) -> BrokerAccountSession:
        """Where this session's orders go. PAPER and RESEARCH_SIMULATION: a
        per-session simulated account ``sim-<session_id>`` (environment
        SIMULATED) built by :class:`SimulatorFactory` and fed by a
        :class:`ReadOnlyMarketData` wrapper of the selected account - never
        the broker account handle itself. BROKER_DEMO: the selected DEMO
        account handle. LIVE: raises LiveTradingDisabledError."""
        ...


@runtime_checkable
class SessionService(Protocol):
    """Start-flow, lifecycle, controls and dashboard service (session-engine
    package). Every method enforces authenticated ownership and is audited.
    The browser never owns timers: every control is a server-side command
    executed by the supervised worker; closing the browser changes nothing
    (v1.3 section 1, scenario S14)."""

    async def create_draft(self, config: SessionConfig, actor: str) -> DraftView: ...

    async def get_draft(self, session_id: str) -> DraftView: ...

    async def edit_draft(
        self, session_id: str, changes: Mapping[str, Any], expected_version: int, actor: str
    ) -> DraftEdit:
        """Apply ``SessionConfig.with_changes`` (re-validated) and return the
        new draft plus explicit diff. Only allowed before Start."""
        ...

    async def cancel_draft(self, session_id: str, actor: str) -> DraftView:
        """Complete a never-started session as CANCELLED_BEFORE_START."""
        ...

    async def preflight(self, session_id: str) -> PreflightResult: ...

    async def start(self, session_id: str, actor: str) -> StartResult:
        """Re-run preflight atomically and start only if it passes. Refuses
        LIVE (LIVE_DISABLED blocker)."""
        ...

    async def pause_entries(self, session_id: str, actor: str) -> DashboardState:
        """Block new exposure; exits, stops and reconciliation continue;
        protection is never cancelled."""
        ...

    async def resume_entries(self, session_id: str, actor: str) -> DashboardState:
        """Lift a pause. Refused once the stop latch is set; resumes through
        RECONCILING if anything is unresolved."""
        ...

    async def stop(self, session_id: str, actor: str) -> DashboardState:
        """Stop and flatten: latch **USER_STOPPED** (the only reason an external
        actor can set; every other latch reason is engine-internal), block
        entries, abandon queued entries, cancel entry orders, close owned
        exposure, reconcile, complete."""
        ...

    async def emergency_stop(self, session_id: str, actor: str) -> DashboardState:
        """Same exposure-reduction intent as ``stop`` with EMERGENCY dispatch
        priority and CRITICAL alerts. Never merely kills the worker."""
        ...

    async def tighten(
        self, session_id: str, changes: Mapping[str, Any], expected_version: int, actor: str
    ) -> RunningChangeView:
        """Apply a tightening to a running session's frozen config
        (``classify_running_change``); loosening is refused."""
        ...

    async def readiness(self, session_id: str) -> ReadinessPanel: ...

    async def supported_combinations(
        self, market_type: MarketType, provider: Provider, connection_id: str, account_id: str
    ) -> Sequence[SupportedCombination]:
        """Combinations the Start flow may offer (registered specs x account
        capabilities). Styles/strategies not listed are never shown."""
        ...

    async def decisions(self, session_id: str, limit: int = 100) -> Sequence[DecisionRecord]: ...


    async def dashboard(self, session_id: str) -> DashboardState: ...

    async def list_sessions(self, mode: Mode | None = None) -> Sequence[SessionSummary]:
        """Each summary is labelled with its mode; no cross-mode aggregates."""
        ...

    async def history(self, query: HistoryQuery) -> HistoryResult: ...


@runtime_checkable
class SimulatorFactory(Protocol):
    """Builds the per-session simulated execution account (WP-S)."""

    async def create_execution_session(
        self,
        *,
        session_id: str,
        config: SessionConfig,
        market_data: ReadOnlyMarketData | None,  # None = replayed fixtures (simulated account)
        fill_policy: FillPolicy,
        seed: int,
    ) -> BrokerAccountSession:
        """Account id ``sim-<session_id>``, environment SIMULATED; order, deal
        and position ids are prefixed with the session id."""
        ...


@runtime_checkable
class EventRouter(Protocol):
    """Registered once per adapter via ``BrokerAdapter.set_event_handler``
    (``handler`` below). Routing order for an ExecutionEvent:
    ``BrokerEventStore.append`` (durable, scoped key) -> the subscribed
    session's ``ExecutionEventProcessor``; QuoteEvents fan out to every
    subscriber of that account (incl. per-session simulators fed read-only);
    ConnectionEvents go to the subscribed workers and **never create a
    worker** (acceptance test 21)."""

    @property
    def handler(self) -> BrokerEventHandler: ...

    def subscribe(self, provider: Provider, environment: BrokerEnvironment, account_id: str,
                  session_id: str, sink: BrokerEventHandler) -> None: ...

    def unsubscribe(self, provider: Provider, environment: BrokerEnvironment, account_id: str,
                    session_id: str) -> None: ...
