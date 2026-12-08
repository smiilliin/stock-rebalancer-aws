"""Portfolio and execution settings for the KIS QSXI-ISA rebalancer."""

PORTFOLIOS = {
    "QSXI-ISA": {
        "allocation": 1.0,
        "weights": {
            "379810": 0.35,  # KODEX 미국나스닥100
            "446720": 0.35,  # SOL 미국배당다우존스
            "453640": 0.18,  # KODEX 미국S&P500헬스케어
            "0064K0": 0.12,  # KODEX 금액티브
        },
    },
}

LEVERAGE_URL = (
    "https://raw.githubusercontent.com/smiilliin/"
    "auto-leverage/refs/heads/master/leverage.json"
)

SYMBOL_LABELS = {
    "379810": "KODEX 미국나스닥100",
    "446720": "SOL 미국배당다우존스",
    "453640": "KODEX 미국S&P500헬스케어",
    "0064K0": "KODEX 금액티브",
}


def format_symbol(symbol):
    label = SYMBOL_LABELS.get(symbol)
    return f"{symbol} ({label})" if label else symbol


REBALANCE_THRESHOLD = 0.02

# Safe defaults: KIS paper environment and order submission disabled.
# Set KIS_ENV=real and KIS_ENABLE_ORDERS=true only after reviewing a dry run.
