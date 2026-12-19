from simple_crra_rebalancer.crra import get_weekly_weights, kalman_filter_weights

from .cache import StockCache
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def _get_weekly_portfolio_returns(
    returns: pd.DataFrame, weekly_weights: pd.DataFrame
) -> pd.Series:
    if not isinstance(returns.index, pd.DatetimeIndex):
        raise TypeError("returns must have a DatetimeIndex")

    returns = returns.sort_index().dropna()
    weights = weekly_weights.reindex(columns=returns.columns)
    portfolio_returns = pd.Series(np.nan, index=returns.index, dtype=float)
    week_periods = returns.index.to_period("W-SUN")

    for period, period_returns in returns.groupby(week_periods):
        if period not in weights.index:
            continue

        period_weights = weights.loc[period]
        if period_weights.isna().any():
            continue

        asset_growth = (1 + period_returns).cumprod().to_numpy()
        portfolio_growth = asset_growth @ period_weights.to_numpy()
        daily_returns = np.empty(len(period_returns))
        daily_returns[0] = portfolio_growth[0] - 1
        daily_returns[1:] = portfolio_growth[1:] / portfolio_growth[:-1] - 1
        portfolio_returns.loc[period_returns.index] = daily_returns

    portfolio_returns.name = "portfolio_return"
    return portfolio_returns.dropna()


def _summarize_backtest(portfolio_returns: pd.Series) -> dict[str, float]:
    if portfolio_returns.empty:
        raise ValueError("Backtest produced no portfolio returns")

    returns = portfolio_returns.to_numpy()
    wealth = np.cumprod(1 + returns)
    cumulative_return = wealth[-1] - 1
    cagr = wealth[-1] ** (252 / len(returns)) - 1 if wealth[-1] > 0 else np.nan
    annualized_volatility = (
        np.std(returns, ddof=1) * np.sqrt(252) if len(returns) > 1 else np.nan
    )
    sharpe_ratio_0rf = (
        np.mean(returns) / np.std(returns, ddof=1) * np.sqrt(252)
        if len(returns) > 1 and np.std(returns, ddof=1) > 0
        else np.nan
    )
    running_peak = np.maximum.accumulate(np.maximum(wealth, 1))
    max_drawdown = np.min(wealth / running_peak - 1)

    return {
        "cumulative_return": float(cumulative_return),
        "cagr": float(cagr),
        "annualized_volatility": float(annualized_volatility),
        "sharpe_ratio_0rf": float(sharpe_ratio_0rf),
        "max_drawdown": float(max_drawdown),
    }


def _get_portfolio_value(portfolio_returns: pd.Series) -> pd.Series:
    if portfolio_returns.empty:
        raise ValueError("Backtest produced no portfolio returns")

    portfolio_value = (1 + portfolio_returns).cumprod()
    initial_value = pd.Series(
        [1.0],
        index=[portfolio_returns.index[0] - pd.Timedelta(days=1)],
    )
    return pd.concat([initial_value, portfolio_value])


def main0():
    tickers = ["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"]

    df = pd.DataFrame(
        {
            ticker: StockCache(ticker, "3y", "1d").data["Close"].pct_change().squeeze()
            for ticker in tickers
        }
    ).dropna()

    gamma = 8.0
    weekly_observations = get_weekly_weights(df, gamma=gamma, n_simulations=5000)
    filtered_weekly_weights = kalman_filter_weights(weekly_observations)

    print(f"Weekly CRRA weight observations (gamma={gamma}):")
    print(weekly_observations.round(3))
    print("\nKalman-filtered weights (apply until the next weekly update):")
    print(filtered_weekly_weights.round(3))


def main1():
    tickers = ["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"]
    returns = pd.DataFrame(
        {
            ticker: StockCache(ticker, "3y", "1d").data["Close"].pct_change().squeeze()
            for ticker in tickers
        }
    ).dropna()

    gamma_values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    backtest_rows = []
    latest_weights = {}

    for gamma in gamma_values:
        weekly_observations = get_weekly_weights(
            returns,
            gamma=gamma,
            n_simulations=1000,
            random_seed=42,
        )
        filtered_weights = kalman_filter_weights(weekly_observations)
        portfolio_returns = _get_weekly_portfolio_returns(returns, filtered_weights)

        backtest_rows.append({"gamma": gamma, **_summarize_backtest(portfolio_returns)})
        latest_weights[gamma] = filtered_weights.iloc[-1]

    performance = pd.DataFrame(backtest_rows).set_index("gamma")
    weights_by_gamma = pd.DataFrame.from_dict(latest_weights, orient="index")
    weights_by_gamma.index.name = "gamma"

    print("Backtest performance by gamma (weekly rebalance, no risk-free rate):")
    print(performance.round(3).to_string())
    print("\nLatest Kalman-filtered portfolio weights by gamma:")
    print(weights_by_gamma.round(3))


def main2():
    tickers = ["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"]
    returns = pd.DataFrame(
        {
            ticker: StockCache(ticker, "3y", "1d").data["Close"].pct_change().squeeze()
            for ticker in tickers
        }
    ).dropna()

    gamma = 8.0
    weekly_observations = get_weekly_weights(
        returns,
        gamma=gamma,
        n_simulations=1000,
        random_seed=42,
    )
    filtered_weights = kalman_filter_weights(weekly_observations)
    portfolio_returns = _get_weekly_portfolio_returns(returns, filtered_weights)
    portfolio_value = _get_portfolio_value(portfolio_returns)
    drawdown = portfolio_value / portfolio_value.cummax() - 1
    summary = _summarize_backtest(portfolio_returns)

    figure, (value_axis, drawdown_axis) = plt.subplots(
        2, 1, figsize=(12, 8), sharex=True
    )
    value_axis.plot(portfolio_value.index, portfolio_value, label="Portfolio")
    value_axis.set_title(
        f"Gamma={gamma:g} weekly Kalman backtest "
        f"(CAGR={summary['cagr']:.1%}, "
        f"max drawdown={summary['max_drawdown']:.1%})"
    )
    value_axis.set_ylabel("Portfolio value (start = 1)")
    value_axis.grid(True, alpha=0.3)
    value_axis.legend()

    drawdown_axis.fill_between(
        drawdown.index, drawdown.to_numpy(), 0, color="tab:red", alpha=0.3
    )
    drawdown_axis.set_ylabel("Drawdown")
    drawdown_axis.set_xlabel("Date")
    drawdown_axis.grid(True, alpha=0.3)

    figure.tight_layout()
    plt.show()


def main3():
    tickers = ["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"]
    returns = pd.DataFrame(
        {
            ticker: StockCache(ticker, "3y", "1d").data["Close"].pct_change().squeeze()
            for ticker in tickers
        }
    ).dropna()

    gamma_values = [5.0, 8.0, 10.0]
    figure, (value_axis, drawdown_axis) = plt.subplots(
        2, 1, figsize=(12, 8), sharex=True
    )

    for gamma in gamma_values:
        weekly_observations = get_weekly_weights(
            returns,
            gamma=gamma,
            n_simulations=1000,
            random_seed=42,
        )
        filtered_weights = kalman_filter_weights(weekly_observations)
        portfolio_returns = _get_weekly_portfolio_returns(returns, filtered_weights)
        portfolio_value = _get_portfolio_value(portfolio_returns)
        drawdown = portfolio_value / portfolio_value.cummax() - 1
        summary = _summarize_backtest(portfolio_returns)

        label = (
            f"gamma={gamma:g} (CAGR={summary['cagr']:.1%}, "
            f"MDD={summary['max_drawdown']:.1%})"
        )
        value_axis.plot(portfolio_value.index, portfolio_value, label=label)
        drawdown_axis.plot(drawdown.index, drawdown, label=f"gamma={gamma:g}")

    value_axis.set_title("Portfolio value comparison by gamma")
    value_axis.set_ylabel("Portfolio value (start = 1)")
    value_axis.grid(True, alpha=0.3)
    value_axis.legend()

    drawdown_axis.set_title("Drawdown comparison")
    drawdown_axis.set_ylabel("Drawdown")
    drawdown_axis.set_xlabel("Date")
    drawdown_axis.grid(True, alpha=0.3)
    drawdown_axis.legend()

    figure.tight_layout()
    plt.show()
