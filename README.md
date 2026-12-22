# umix_rebalancer — Toss Securities Portfolio Rebalancer

A weekly portfolio rebalancer for Toss Securities US stock accounts. It selects target weights with a rolling CRRA/log utility mixture, applies the M7 fixed-inertia rule, and uses Yahoo Finance prices to prepare fractional-share orders.

The configured portfolio has seven tickers: `V`, `KO`, `MMM`, `TMO`, `KMI`, `LIN`, and `BOXX`. The utility and inertia structure follows M7; this live application uses its configured seven-ticker universe.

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

## Target selection

- Yahoo Finance supplies up to 10 years of adjusted daily prices. Only returns dated before the target week's Monday are used.
- Before BOXX's first observed return, the model fills BOXX with its observed geometric average daily return. At least 147 aligned daily observations are required.
- Each candidate target uses 20-trading-day utility blocks, gamma 6, a 126-day exponential half-life, a 50% per-asset cap, 40% single-factor covariance shrinkage, and 250 simulated candidates.
- Rolling alpha is selected from 0.00 through 1.00 in 0.05 steps. Shadow portfolios are scored over the latest 126 realized trading days. Alpha starts at 0.30 and begins updating every 20 realized trading days after a full 126-day shadow window is available; because shadow portfolios first need utility history, this takes roughly 250 aligned return observations. Selection retains at least 90% of pure-log CAGR when possible, then prefers the smallest maximum drawdown; Sharpe breaks ties, followed by the lower CRRA alpha. Shadow rebalances include 10 bps transaction costs.
- When a week's target is first calculated, the rolling-alpha shadow paths are reconstructed from the available historical returns. The selected target is saved once per ISO week and reused on later runs that week.

## Rebalance and orders

- The M7 inertia rate is 10%: each run moves the invested ticker mix 10% toward the selected target. An account with no invested holdings starts at the selected target. Cash is used to fund orders and is not counted as BOXX shares.
- The order plan values holdings using Yahoo Finance's latest available 1-minute close and includes USD buying power in account equity. The 2 percentage-point rebalance band is checked against the current account weight and the selected weekly target; order sizes use the blended 10% target.
- Existing open orders block a new plan. Non-USD and out-of-portfolio holdings also block rebalancing.
- The default is read-only (`TOSS_DRY_RUN=true`). Live submission requires both `TOSS_DRY_RUN=false` and `TOSS_ENABLE_ORDERS=true`.
- US fractional buys use USD `orderAmount` market orders. Fractional sells use decimal `quantity` to at most 6 decimal places. Toss accepts fractional orders only during its supported regular-session window. An accepted order is not necessarily filled.
- Sells are submitted first. If any sell is submitted, the runner stops; check fills and rerun to prepare buys using refreshed account state. Live orders include `clientOrderId` idempotency keys.
- Buy amounts are capped by available buying power with a 1% cash buffer.

## Saved weekly targets

Targets are stored in `weekly_weights.json` beside the project by default. Set `TOSS_WEEKLY_WEIGHTS_FILE` to use another path. In Docker, the configured path is `/var/lib/stock-rebalancer/weekly_weights.json`; mount that directory on a persistent volume to retain the week's target when replacing the container.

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
