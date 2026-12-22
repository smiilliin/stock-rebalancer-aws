# Toss Securities CRRA Rebalancer

The command line rebalancer estimates portfolio weights with a 4-week CRRA/log utility mixture and uses Yahoo Finance for market data. Toss Securities Open API is used for account state and order submission. The portfolio is intentionally fixed to seven tickers: `V`, `KO`, `MMM`, `TMO`, `KMI`, `LIN`, and `BOXX`.

## Setup

Create a Toss Open API client in Toss WTS, register the IP address that will run this program, and copy `.env.example` to `.env`. `TOSS_ACCOUNT_SEQ` is the numeric `accountSeq` from `GET /api/v1/accounts`, not an account number.

```dotenv
TOSS_CLIENT_ID=your_client_id
TOSS_CLIENT_SECRET=your_client_secret
TOSS_ACCOUNT_SEQ=1
TOSS_DRY_RUN=true
TOSS_ENABLE_ORDERS=false
```

Install dependencies and run a dry run locally:

```powershell
uv sync
uv run python main.py
```

## Portfolio and execution

- Weekly selected targets use the M7 rolling-alpha CRRA/log utility structure: gamma 6, 20-trading-day scenario blocks, 126-day exponential half-life and alpha lookback, 50% per-asset cap, 40% single-factor covariance shrinkage, 250 candidates, and alpha values from 0.00 to 1.00 in 0.05 steps. Alpha is updated every 20 realized trading days, retaining at least 90% of pure-log CAGR when possible, then preferring the smallest maximum drawdown (Sharpe breaks ties, followed by the lower CRRA mix). Shadow portfolios include 10 bps rebalance costs.
- Execution follows M7 fixed inertia: each run moves 10% of the invested ticker mix toward the selected target weights. Cash funds orders and is not counted as BOXX holdings. An all-cash account starts directly at the selected allocation. The blended target is recalculated from current holdings every run; only the selected weekly target is cached.
- The weight engine downloads 10 years of adjusted daily prices from Yahoo Finance and uses only dates before the target week's Monday. Yahoo history also supplies synthetic pre-listing BOXX returns using its observed geometric average.
- Target weights are calculated once per ISO week and saved for reuse on later runs that week. If no saved weights exist, the first run calculates and saves them.
- Weekly targets are stored in a local JSON file. The Docker image writes it inside the container at `/var/lib/stock-rebalancer/weekly_weights.json`; the `docker run` command below mounts a named volume there so the file survives container removal and replacement. When running directly on the host, the default is `weekly_weights.json` beside the project, or set `TOSS_WEEKLY_WEIGHTS_FILE` to another writable path.
- The order plan uses USD account holdings and buying power from Toss, with holding values and fractional share estimates calculated from Yahoo Finance's latest available 1-minute close. A 2 percentage-point rebalance band is applied.
- The first run is read-only. Order submission requires both `TOSS_DRY_RUN=false` and `TOSS_ENABLE_ORDERS=true`.
- US fractional buys are submitted as USD `orderAmount` market orders; fractional sells use decimal `quantity` (up to 6 decimal places). Per the Toss Open API, fractional orders are accepted only from regular-session open until one hour before close. The API accepting an order does not mean it filled. After any sell orders, the runner stops so holdings can be refreshed before a separate run submits buys.
- Live orders are market orders with `clientOrderId` idempotency keys.
- The implementation refuses to proceed when it sees non-USD or out-of-portfolio holdings.

## Docker Hub and EC2

The Docker image is published to `smiilliin/stock-rebalancer-aws`. Create that repository in Docker Hub, then add the GitHub Actions repository secret `DOCKERHUB_TOKEN` (a Docker Hub access token). Publishing runs on pushes to `master` and from the Actions `workflow_dispatch` button. Each run pushes both `latest` and the commit SHA tag for `linux/amd64` and `linux/arm64`.

The container runs the rebalancer once and exits. On EC2, schedule `docker run` with cron or a systemd timer. Mount a persistent volume at `/var/lib/stock-rebalancer` so the saved weekly targets survive container replacement:

```bash
docker volume create stock-rebalancer-state
docker pull smiilliin/stock-rebalancer-aws:latest
docker run --rm --env-file /opt/stock-rebalancer/.env \
  -v stock-rebalancer-state:/var/lib/stock-rebalancer \
  smiilliin/stock-rebalancer-aws:latest
```

Keep `.env` on the EC2 host and set the live-order flags only after reviewing the dry-run output. The image does not contain credentials or the weekly state file.

Toss API access requires the caller's IP to be registered in Toss WTS. Yahoo Finance must be reachable when calculating weekly targets and preparing each order plan.

## API references

- [Toss Securities Open API guide](https://developers.tossinvest.com/)

Toss account and order endpoints require `X-Tossinvest-Account`. Yahoo Finance supplies historical returns and the latest available price used for order sizing.
