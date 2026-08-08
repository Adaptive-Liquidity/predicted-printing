"""Phase 1 calibration gate: does the fair-value model out-forecast the book?

`run_calibration` is the only entry point. It is deliberately a *reporting*
module and not a fitting module: it assembles settled windows from the
backfill archives, scores `model/fair_value.py` against the market midpoint,
and writes `analysis/RESULTS.md`. Nothing in here writes back into `model/`,
so a bad verdict cannot be quietly turned into a good one by a later run.
"""
