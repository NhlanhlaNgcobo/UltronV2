# Model validation report - template (v1.3 section 3)

No model has been validated in this build. A strategy may become operational only with an APPROVED `ModelValidationRecord` (`backend/validation/base.py`) whose evidence below is complete. Declare every policy **before** evaluating the holdout.

| Field | Value |
|---|---|
| Record id / status | `<id>` / CANDIDATE |
| Strategy key (market, style, provider, strategy@version, model) | |
| Research spec id and content hash | |
| Validation scope (broker, instruments, directions) | |
| Dataset (source, licence, first/last timestamp, resolution, bid/ask, candle-only?) | |
| Feature definitions and code revision | |
| Splits: train / calibration / test, embargo, label horizon, max feature lookback, walk-forward folds | |
| Label definition (85% event) and cost definition | |
| Calibration method, reliability plot ref, Brier score, log loss | |
| Lower-bound policy (method, confidence level, block length, declared at) | |
| Effective-sample policy (min effective samples, min independent blocks, declared at) | |
| Eligible predictions / executed trades / independent time blocks / effective sample size | |
| Traded-region minimum probability; observed success rate; one-sided lower bound | |
| Out-of-sample net expectancy (R), avg win / loss (R), net-positive rate, max drawdown, profit factor, turnover, exposure | |
| Fee, spread and slippage assumptions; rejected orders; timeout outcomes | |
| Stress cases (criteria declared before running) and results | |
| Trials recorded and trial registry ref (incl. failed candidates) | |
| Holdout reused for selection? Leakage checks passed? | |
| Approved by / at; expiry; review rules | |

`validation_problems(record, now)` must return no problems; any `INSUFFICIENT_EFFECTIVE_SAMPLE`, `LOWER_BOUND_BELOW_THRESHOLD`, `FEATURE_LEAKAGE`, `SPLIT_OVERLAP`, `HOLDOUT_REUSED` or `CANDLE_ONLY_SCALPING` keeps the gate closed.
