"""ILLUSTRATIVE PAPER FIXTURES - not broker data.

Instrument definitions used by the built-in simulated accounts when no
broker account supplies real specs. Values are typical of retail ECN
accounts (documented below) so sizing, margin and cost logic can be
exercised end to end; they are **not** any broker's actual terms. When a
PAPER session reads a broker DEMO/testnet account, that account's real
specs replace these (``ReadOnlyMarketData``).

* FX: contract 100,000 base units per lot; min 1,000 units, step 1,000;
  commission 35 USD per million notional per side (~3.50 per standard lot
  per side) with a 0.01 USD per-fill minimum; 1:30 margin (3.33%);
  financing in pips with triple charge on Wednesday; New York close
  schedule (Sunday 17:00 to Friday 17:00 America/New_York).
* Crypto spot: Binance-style 0.1% taker fee, long-only, always open,
  unleveraged (no margin rule).
"""

from __future__ import annotations

from decimal import Decimal

from backend.brokers.base import (
    CommissionRule,
    FinancingRule,
    InstrumentSpec,
    MarginRule,
    StopDistanceRule,
    TradingScheduleSpec,
    WeeklyInterval,
)
from backend.core.enums import (
    BrokerEnvironment,
    CommissionType,
    FinancingType,
    MarketType,
    Provider,
    StopDistanceUnit,
    TradingAvailability,
    VolumeStepOrigin,
)
from backend.core.money import Money

__all__ = [
    "FIXTURE_LABEL",
    "FX_SCHEDULE",
    "CRYPTO_SCHEDULE",
    "paper_instrument_specs",
    "FX_SYMBOLS",
    "CRYPTO_SYMBOLS",
    "REFERENCE_PRICES",
]

FIXTURE_LABEL = "ILLUSTRATIVE PAPER FIXTURE - not broker data"

_DAY = 86400
FX_SCHEDULE = TradingScheduleSpec(
    timezone="America/New_York",
    weekly_intervals=(WeeklyInterval(start_second=17 * 3600, end_second=5 * _DAY + 17 * 3600),),
)
CRYPTO_SCHEDULE = TradingScheduleSpec(timezone="UTC", always_open=True)

#: (base, quote, digits, pip, long_swap_pips, short_swap_pips)
_FX: dict[str, tuple[str, str, int, str, str, str]] = {
    "EURUSD": ("EUR", "USD", 5, "0.0001", "-0.65", "0.21"),
    "GBPUSD": ("GBP", "USD", 5, "0.0001", "-0.40", "0.05"),
    "USDJPY": ("USD", "JPY", 3, "0.01", "1.10", "-2.90"),
    "USDZAR": ("USD", "ZAR", 5, "0.0001", "-9.50", "5.10"),
    "EURGBP": ("EUR", "GBP", 5, "0.0001", "-0.30", "0.02"),
}
_CRYPTO: dict[str, tuple[str, str, int, str, str]] = {
    # base, quote, price digits, min qty, step
    "BTCUSDT": ("BTC", "USDT", 2, "0.00001", "0.00001"),
    "ETHUSDT": ("ETH", "USDT", 2, "0.0001", "0.0001"),
}
FX_SYMBOLS = tuple(_FX)
CRYPTO_SYMBOLS = tuple(_CRYPTO)

#: Starting points for the labelled synthetic quote generator only.
REFERENCE_PRICES: dict[str, Decimal] = {
    "EURUSD": Decimal("1.08000"),
    "GBPUSD": Decimal("1.27000"),
    "USDJPY": Decimal("151.000"),
    "USDZAR": Decimal("18.20000"),
    "EURGBP": Decimal("0.85000"),
    "BTCUSDT": Decimal("65000.00"),
    "ETHUSDT": Decimal("3200.00"),
}


def paper_instrument_specs(
    account_id: str,
    *,
    provider: Provider = Provider.SIMULATED,
    environment: BrokerEnvironment = BrokerEnvironment.SIMULATED,
) -> dict[str, InstrumentSpec]:
    """Illustrative specs keyed by canonical symbol; instrument ids are
    account-prefixed (``<account_id>:<symbol>``) so they never collide with
    broker ids."""
    out: dict[str, InstrumentSpec] = {}
    for sym, (base, quote, digits, pip, swap_l, swap_s) in _FX.items():
        pip_d = Decimal(pip)
        out[sym] = InstrumentSpec(
            provider=provider,
            environment=environment,
            account_id=account_id,
            broker_instrument_id=f"{account_id}:{sym}",
            broker_symbol=sym,
            canonical_symbol=sym,
            market_type=MarketType.FOREX,
            base_currency=base,
            quote_currency=quote,
            price_digits=digits,
            pip_size=pip_d,
            contract_size=Decimal(100_000),
            min_quantity=Decimal(1000),
            max_quantity=Decimal(10_000_000),
            quantity_step=Decimal(1000),
            step_origin=VolumeStepOrigin.ZERO,
            trading_availability=TradingAvailability.ENABLED,
            short_selling_allowed=True,
            schedule=FX_SCHEDULE,
            commission=CommissionRule(
                commission_type=CommissionType.PER_MILLION_NOTIONAL,
                rate=Decimal(35),
                rate_currency="USD",
                minimum=Money(Decimal("0.01"), "USD"),
            ),
            financing=FinancingRule(
                financing_type=FinancingType.PIPS,
                long_rate=Decimal(swap_l),
                short_rate=Decimal(swap_s),
                triple_charge_weekday=2,
                rollover_time_utc_minutes=21 * 60,
            ),
            margin=MarginRule(initial_margin_rate=Decimal("0.0333")),
            stop_distance=StopDistanceRule(
                min_stop_loss_distance=pip_d * 2,
                min_take_profit_distance=pip_d * 2,
                unit=StopDistanceUnit.PRICE,
                verified=True,
            ),
        )
    for sym, (base, quote, digits, min_q, step) in _CRYPTO.items():
        out[sym] = InstrumentSpec(
            provider=provider,
            environment=environment,
            account_id=account_id,
            broker_instrument_id=f"{account_id}:{sym}",
            broker_symbol=sym,
            canonical_symbol=sym,
            market_type=MarketType.CRYPTO_SPOT,
            base_currency=base,
            quote_currency=quote,
            price_digits=digits,
            pip_size=None,
            contract_size=Decimal(1),
            min_quantity=Decimal(min_q),
            max_quantity=None,
            quantity_step=Decimal(step),
            step_origin=VolumeStepOrigin.ZERO,
            trading_availability=TradingAvailability.ENABLED,
            short_selling_allowed=False,
            schedule=CRYPTO_SCHEDULE,
            commission=CommissionRule(
                commission_type=CommissionType.PERCENTAGE_OF_VALUE, rate=Decimal("0.001"), charged_per_side=True
            ),
            financing=FinancingRule(financing_type=FinancingType.NONE),
            margin=None,
            stop_distance=StopDistanceRule(
                min_stop_loss_distance=Decimal("0.01"),
                min_take_profit_distance=Decimal("0.01"),
                unit=StopDistanceUnit.PRICE,
                verified=True,
            ),
        )
    return out
