# Toss Securities CRRA Rebalancer

The command line rebalancer estimates portfolio weights with the `simple-CRRA-rebalancer` project and trades through the Toss Securities Open API. The portfolio is intentionally fixed to the seven CRRA project tickers: `V`, `KO`, `MMM`, `TMO`, `KMI`, `LIN`, and `BOXX`.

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

- CRRA risk aversion is `gamma=8`; the weight search uses adjusted daily candles, at most 200 observations per ticker, and 20,000 Dirichlet candidates.
- Target weights are calculated once per ISO week using only candles dated before that week's Monday, then saved and reused for every run that week. If no saved weights exist, the first run calculates and saves them.
- Weekly targets are stored in a local JSON file. Set `TOSS_WEEKLY_WEIGHTS_FILE` to a persistent EC2 path, such as `/var/lib/stock-rebalancer/weekly_weights.json`, and make sure the service user can write there. The default is `weekly_weights.json` beside the project.
- The order plan uses USD account holdings plus USD buying power, whole-share quantities, and a 2 percentage-point rebalance band.
- The first run is read-only. Order submission requires both `TOSS_DRY_RUN=false` and `TOSS_ENABLE_ORDERS=true`.
- Live orders are market orders with `clientOrderId` idempotency keys. The API accepting an order does not mean it filled. After any sell orders, the runner stops so holdings can be refreshed before a separate run submits buys.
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

The Toss API exposes at most 200 candles per request. This means the CRRA estimate uses roughly 200 recent trading sessions rather than the longer Yahoo Finance history used by the research project. Toss API access also requires the caller's IP to be registered in Toss WTS.

## API references

- [Toss Securities Open API guide](https://developers.tossinvest.com/)
- [Market data and candle API](https://developers.tossinvest.com/docs/market-data)

Account and order endpoints require `X-Tossinvest-Account`; price and candle endpoints require only the OAuth bearer token.
