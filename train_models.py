import os
from pathlib import Path
import sys

GARCH_DIR = Path(__file__).with_name("garch_kalman_rebanalcer")
if not GARCH_DIR.is_dir():
    raise RuntimeError(f"GARCH source directory not found: {GARCH_DIR}")
sys.path.insert(0, str(GARCH_DIR))

from market_data import fetch_yahoo_data
from model_store import save_trained_models
from trainer import train_universe


MODEL_OUTPUT_PATH = Path(__file__).with_name("trained_models.json")


def parse_training_tickers(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("TRAINING_TICKERS must be a comma-separated ticker list")

    tickers = [ticker.strip() for ticker in value.split(",")]
    if any(not ticker or not ticker.isalnum() for ticker in tickers):
        raise ValueError("TRAINING_TICKERS contains an invalid KIS ticker code")
    if len(set(tickers)) != len(tickers):
        raise ValueError("TRAINING_TICKERS contains duplicate ticker codes")
    return tickers


def build_yahoo_ticker_map(kis_symbols, suffix=".KS"):
    if suffix not in {".KS", ".KQ"}:
        raise ValueError("YAHOO_TICKER_SUFFIX must be '.KS' or '.KQ'")
    if not kis_symbols:
        raise ValueError("No training tickers are available for model training")
    if len(set(kis_symbols)) != len(kis_symbols):
        raise ValueError("Training tickers contain duplicate ticker codes")
    if any(not symbol or "." in symbol for symbol in kis_symbols):
        raise ValueError("Expected KIS ticker codes without Yahoo suffixes")

    return {f"{symbol}{suffix}": symbol for symbol in kis_symbols}


def train_models(
    tickers,
    *,
    output_path=MODEL_OUTPUT_PATH,
    yahoo_suffix=".KS",
    data_fetcher=fetch_yahoo_data,
    trainer=train_universe,
    saver=save_trained_models,
):
    kis_symbols = parse_training_tickers(tickers)
    yahoo_to_kis = build_yahoo_ticker_map(
        kis_symbols,
        suffix=yahoo_suffix,
    )
    yahoo_data = data_fetcher(
        tuple(yahoo_to_kis),
        lookback_days=700,
    )
    training_data = {
        yahoo_to_kis[yahoo_ticker]: ticker_data
        for yahoo_ticker, ticker_data in yahoo_data.items()
    }
    if set(training_data) != set(kis_symbols):
        raise RuntimeError(
            "Historical data did not include every requested training ticker"
        )

    models = trainer(training_data)
    return saver(
        models,
        output_path,
        metadata={
            "provider": "Yahoo Finance",
            "exchange_timezone": "Asia/Seoul",
            "yahoo_ticker_suffix": yahoo_suffix,
            "training_tickers": sorted(kis_symbols),
        },
    )


def main():
    from dotenv import load_dotenv

    load_dotenv()
    output_path = train_models(
        os.getenv("TRAINING_TICKERS", ""),
        yahoo_suffix=os.getenv("YAHOO_TICKER_SUFFIX", ".KS"),
    )
    print(f"Saved trained models: {output_path}")


if __name__ == "__main__":
    main()
