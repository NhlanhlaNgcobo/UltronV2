"""OANDA v20 adapter: documented extension point only (spec section 5).

Not implemented in this build; :class:`OandaAdapter` reports itself unavailable
and never opens a connection. Notes for a future implementation (from
docs/research/ctrader-open-api.md section 11.1):

* Eligibility: v20 accounts in all divisions except OANDA Global Markets and
  OANDA TMS Brokers S.A. Eligibility must be confirmed per user before the
  provider is offered.
* Auth: personal access token from the Account Management Portal (static, not
  OAuth); header format UNVERIFIED (presumably ``Authorization: Bearer``).
* Hosts: practice ``api-fxpractice.oanda.com`` / ``stream-fxpractice.oanda.com``;
  live ``api-fxtrade.oanda.com`` / ``stream-fxtrade.oanda.com``. Only practice
  may ever be allow-listed while Live is disabled.
* Limits: 120 REST requests/s per IP, 20 streams per IP, 2 new connections/s.
* Numbers are decimal strings (map straight to ``Decimal``); sizes are units;
  signed units encode direction. Mapping: ``pipLocation`` = -pipPosition,
  ``displayPrecision`` = price_digits, ``minimumTradeSize`` = min_quantity,
  step = 10^-tradeUnitsPrecision, ``marginRate`` -> MarginRule,
  ``commission``/``financing``/``guaranteedStopLossOrderMode`` -> the
  corresponding InstrumentSpec rules.
* Netting/hedging behaviour of OANDA accounts: UNVERIFIED.
"""

from backend.brokers.oanda.adapter import OandaAdapter

__all__ = ["OandaAdapter"]
