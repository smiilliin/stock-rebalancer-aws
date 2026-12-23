# Toss Securities Portfolio Rebalancer

A weekly rebalancer for US stock accounts at Toss Securities. It selects a portfolio with a rolling CRRA/log utility mixture, applies the Exp14 M8 risk-target deadband overlay, and prepares fractional-share orders from current account holdings.

The live universe is `V`, `KO`, `MMM`, `TMO`, `KMI`, `LIN`, and `BOXX`. The M8 risk overlay treats the first six tickers as risky assets and `BOXX` as the cash proxy. The Exp14 research project is not imported or required at runtime; the live implementation is maintained in this repository.

## Setup

Create a Toss Open API client in Toss WTS, register the IP address that will run this program, and copy `.env.example` to `.env`. `TOSS_ACCOUNT_SEQ` is the numeric `accountSeq` from `GET /api/v1/accounts`, not an account number.

```dotenv
TOSS_CLIENT_ID=your_client_id
TOSS_CLIENT_SECRET=your_client_secret
TOSS_ACCOUNT_SEQ=1
TOSS_DRY_RUN=true
TOSS_ENABLE_ORDERS=false
```

Install dependencies and run the default dry run:

```powershell
uv sync
uv run python main.py
```

## Weekly target calculation

1. Yahoo Finance supplies up to 10 years of adjusted daily prices. Only returns dated before the target week's Monday are used.
2. The rolling CRRA/log utility mixture selects a target. It uses 20-trading-day utility blocks, gamma 6, a 126-day exponential half-life, a 50% per-asset cap, 40% single-factor covariance shrinkage, and 250 simulated candidates. Rolling alpha is selected from 0.00 through 1.00 in 0.05 steps using the trailing 126 realized trading days. Shadow rebalances include 10 bps transaction costs.
3. The account's invested ticker mix is moved 10% toward the selected target. An all-cash account starts at the selected target.
4. The M8 overlay then estimates annualized volatility of that blended allocation from up to 126 daily returns with a 21-day exponential half-life. It calculates the largest risky-asset scale `k` that keeps forecast volatility at or below 12%, assigning the residual allocation to `BOXX`.
5. M8 reduces risk immediately when the 12% cap requires a lower `k`. On recovery, it holds when the increase in `k` is at most 0.040; otherwise it moves halfway toward the cap's `k` (`rho=0.50`).
6. The raw utility target, final M8 target, and resulting `risk_scale` are saved for the ISO week. Later runs reuse that week's M8 target without advancing the deadband state again. Legacy weekly-weight files without `risk_scale` start the M8 state at `k=1.0`.

At least 147 aligned daily returns are required for utility-target calculation; the volatility estimator itself requires at least 63 observations. BOXX returns before its first observed return are filled with its observed geometric average daily return.

## Rebalance and orders

- The order plan values holdings using Yahoo Finance's latest available 1-minute close and includes USD buying power in account equity. The 2 percentage-point rebalance band is checked against the final M8 target; order sizes use the blended, risk-scaled target. Cash buying power funds orders and is not counted as BOXX shares.
- Existing open orders block a new plan. Non-USD and out-of-portfolio holdings also block rebalancing.
- The default is read-only (`TOSS_DRY_RUN=true`). Live submission requires both `TOSS_DRY_RUN=false` and `TOSS_ENABLE_ORDERS=true`.
- US fractional buys use USD `orderAmount` market orders. Fractional sells use decimal `quantity` to at most 6 decimal places. Toss accepts fractional orders only during its supported regular-session window. An accepted order is not necessarily filled.
- Sells are submitted first. If any sell is submitted, the runner stops; check fills and rerun to prepare buys using refreshed account state. Live orders include `clientOrderId` idempotency keys.
- Buy amounts are capped by available buying power with a 1% cash buffer.

## Saved weekly state

The weekly target and M8 `risk_scale` are stored in `weekly_weights.json` beside the project by default. Set `TOSS_WEEKLY_WEIGHTS_FILE` to use another path. In Docker, the configured path is `/var/lib/stock-rebalancer/weekly_weights.json`; mount that directory on a persistent volume to retain the target and M8 state when replacing the container.

## Tests

Run the full test suite with:

```powershell
uv run python -m unittest discover -s tests -v
```

## Docker Hub and EC2

The Docker image is published to `smiilliin/stock-rebalancer-aws`. Create that repository in Docker Hub, then add the GitHub Actions repository secret `DOCKERHUB_TOKEN`. Publishing runs on pushes to `master` and from the Actions `workflow_dispatch` button. Each run pushes `latest` and the commit SHA tag for `linux/amd64` and `linux/arm64`.

The container runs the rebalancer once and exits. On EC2, schedule `docker run` with cron or a systemd timer. Mount a persistent volume at `/var/lib/stock-rebalancer`:

```bash
docker volume create stock-rebalancer-state
docker pull smiilliin/stock-rebalancer-aws:latest
docker run --rm --env-file /opt/stock-rebalancer/.env \
  -v stock-rebalancer-state:/var/lib/stock-rebalancer \
  smiilliin/stock-rebalancer-aws:latest
```

Keep `.env` on the EC2 host. The image does not contain credentials or the weekly state file. Toss API access requires the caller's IP to be registered in Toss WTS, and Yahoo Finance must be reachable for target calculations and order planning.

## API reference

- [Toss Securities Open API guide](https://developers.tossinvest.com/)

Toss account and order endpoints require `X-Tossinvest-Account`.
