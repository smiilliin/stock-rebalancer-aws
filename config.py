"""Fixed CRRA portfolio definition and rebalance settings."""

TICKERS = ("V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX")
GAMMA = 6.0
REBALANCE_THRESHOLD = 0.02
# M7 applies ten percent of the gap between current weights and the
# utility-selected target at each weekly rebalance.
TARGET_ADJUSTMENT_RATE = 0.10
# Exp14 M8 risk-target deadband settings.
RISK_TARGET_VOLATILITY = 0.12
RISK_LOOKBACK_DAYS = 126
RISK_HALF_LIFE_DAYS = 21.0
RISK_MIN_HISTORY_DAYS = 63
RISK_DEADBAND = 0.040
RISK_RECOVERY_SPEED = 0.50
