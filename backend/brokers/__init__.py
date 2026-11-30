"""Provider-neutral execution layer (spec section 18).

* ``base`` - frozen contracts (BrokerAdapter, capabilities, instruments, orders).
* ``ctrader`` - first forex adapter, DEMO only (work package E).
* ``paper`` - simulated venue for PAPER and RESEARCH_SIMULATION (work package S; realism contract in ``paper/policy.py``).
* ``binance`` - crypto spot adapter interface stub (work package S).
* ``oanda``, ``ig`` - documented extension points; report unavailable.
"""
