"""Fixed CRRA portfolio definition and rebalance settings."""

TICKERS = ("V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX")
GAMMA = 6.0
REBALANCE_THRESHOLD = 0.02
# M7 applies ten percent of the gap between current weights and the
# utility-selected target at each weekly rebalance.
TARGET_ADJUSTMENT_RATE = 0.10
