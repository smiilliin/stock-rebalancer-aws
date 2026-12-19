import pandas as pd
import yfinance as yf

from . import PROJECT_ROOT


class StockCache:
    ticker: str
    interval: str
    period: str
    data: pd.DataFrame

    def __init__(self, ticker: str, period: str, interval: str):
        self.ticker = ticker
        self.period = period
        self.interval = interval

        output_dir = PROJECT_ROOT / "cache"
        output_dir.mkdir(parents=True, exist_ok=True)

        path = output_dir / f"{ticker}_{period}_{interval}.pkl"

        if path.exists():
            data = pd.read_pickle(path)
            self.data = data

            return

        print(f"No data was found in {str(path):>5} Downloading...")

        data = yf.download(ticker, interval=interval, period=period)

        self.data = data
        data.to_pickle(path)
