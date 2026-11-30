"""IG REST + Lightstreamer adapter: documented extension point only (spec section 5).

Not implemented in this build; :class:`IgAdapter` reports itself unavailable
and never opens a connection. Notes for a future implementation (from
docs/research/ctrader-open-api.md section 11.2):

* Eligibility: an API key requires a *live* IG account; the demo account must
  use the same email. IG South Africa no longer opens trading accounts for new
  applicants (new applications go to IG International). Eligibility must be
  confirmed per user jurisdiction before the provider is offered.
* Products are CFDs / spread bets; markets are identified by EPIC.
* REST demo host appears as ``demo-api.ig.com/gateway/deal/...``; streaming
  uses Lightstreamer (items = markets, fields = bid/ask).
* UNVERIFIED (labs.ig.com guide returned HTTP 500 during research): live base
  URL, session headers (commonly ``X-IG-API-KEY``, ``CST``,
  ``X-SECURITY-TOKEN``, ``Version``), token lifetimes, rate limits, size units
  (contracts vs amount per point), deal-reference confirmation flow,
  netting/hedging behaviour.
"""

from backend.brokers.ig.adapter import IgAdapter

__all__ = ["IgAdapter"]
