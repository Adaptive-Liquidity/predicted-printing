"""Phase 1 historical backfill.

The recorder captures what has no history endpoint. This package fetches what
does: settled windows, their resolutions, and the price and trade series that
can still be pulled after the fact. Each source is a standalone module so a
failing venue cannot take the others down with it.
"""
