# Toss Securities Portfolio Rebalancer

Main9 tracks a virtual portfolio using a previously trained OU-HJB value-function model and compares it with an actual US equity account at Toss Securities. The current allocation universe is **V, KO, LIN, KMI, TMO, BOXX**. USD cash is counted separately from BOXX.

## Getting started

Create a Toss Open API client in Toss WTS and register the IP address of the machine running the program. Copy `.env.example` to `.env`. `TOSS_ACCOUNT_SEQ` is the numeric `accountSeq` from the account endpoint, not an account number.

```dotenv
TOSS_CLIENT_ID=your_client_id
TOSS_CLIENT_SECRET=your_client_secret
TOSS_ACCOUNT_SEQ=1
TOSS_DRY_RUN=true
TOSS_ENABLE_ORDERS=false
```

```powershell
uv sync
```

## Main9 usage

| Command | Purpose |
| --- | --- |
| `main9-live-plan` | Update the virtual portfolio, read the current account, and print/save an order plan without submitting orders. |
| `main9-submit` | Refresh and display the plan in an interactive terminal for submission by the account holder. |
| `main9` | Offline research/replay using supplied fixtures, with no broker API access. |

### 1. Preview and save a plan

```powershell
uv run --env-file .env python -B main.py main9-live-plan --state-dir main9_state/local-test
```

The planner is intrinsically planning-only; there is no `--read-only` argument. The output includes the completed trading session, whether the virtual policy was updated, the next policy session, current/target allocation, and a sell-and-buy order table. All six assets and USD appear even when there are no orders.

Illustrative output (not live prices or allocation):

```text
Symbol     Current %    Target %      Gap pp
--------------------------------------------
V              15.00       16.00       +1.00
KO             16.00       16.00       +0.00
LIN            16.00       16.00       +0.00
KMI            16.00       16.00       +0.00
TMO            16.00       16.00       +0.00
BOXX           20.00       20.00       +0.00
USD             1.00        0.00       -1.00
--------------------------------------------
Total         100.00      100.00       +0.00
```

Gap is target minus current, in percentage points. The separate order table displays sell share quantities and estimated net proceeds, buy USD amounts and totals.

### 2. Submit a reviewed plan

```powershell
uv run --env-file .env python -B main.py main9-submit --state-dir main9_state/local-test
```

This command refreshes the plan, displays the allocation and order tables, and requests one confirmation for the entire plan from the account holder. No order IDs or digests need to be entered. If there are no proposed orders, it exits without asking. The account holder must submit from their own interactive terminal; the scheduled job remains planning-only.

## Main9 model and tracking

- The bundled NumPy checkpoint supplies the trained value-function model; daily operation does not retrain the neural network.
- At the beginning of a month, market estimates are fitted from the preceding 252 trading-session returns using Bayesian mean estimation and GARCH volatility. The model updates its virtual policy every five trading sessions within that month. The virtual weights drift between policy updates.
- The virtual portfolio begins with 16% in each of the five risky assets and 20% in BOXX; BOXX exposure is dynamic, not a minimum allocation. Virtual BOXX returns use a 3% annual proxy.
- Actual holdings are compared against the latest virtual weights on **every invocation**, including non-policy days and repeated calls on the same completed session. Repeating a session does not advance the virtual state twice. This operational cadence differs from the research-only Main23 decision-day tracking experiment.
- Orders are proposed when the absolute gap exceeds 0.25 percentage points of account NAV and the minimum order is $1. Planning uses a 10 bp fee estimate and $0.01 USD reserve; fractional sells are rounded down to six decimal places and buys to cents.
- The sell and buy sides are planned together using estimated net sell proceeds. During submission, sell fills and actual USD buying power are checked before buying; approved buy amounts are maxima and may be reduced proportionately. Accepted orders are not necessarily filled. If a submission is uncertain, inspect the broker status before retrying.

## Persistent state

Use the same `--state-dir` path for planning and submission. The live state (`live-v1.json`), latest review (`review-v1.json`), lock and batch receipts are kept there. Keep the folder across container replacements and do not commit it. Model history, account identity, order status and out-of-universe holdings are validated; an existing M7/M8 target is not reused by Main9.

## EC2 and Docker Hub

GitHub Actions publishes `smiilliin/stock-rebalancer-aws:latest` and the commit SHA tag on pushes to `master` (or manual workflow dispatch), for amd64 and arm64. The workflow requires the repository secret `DOCKERHUB_TOKEN`.

The scheduled run below **only prepares a plan**. Keep the existing persistent volume and state directory if upgrading a running Main9 installation. Substitute the instance ID, AWS region and CloudWatch group; the credential file stays on the EC2 host.

```bash
#!/bin/bash
set -euo pipefail

INSTANCE_ID="i-REPLACE_WITH_INSTANCE_ID"
AWS_REGION="REPLACE_WITH_AWS_REGION"
IMAGE="smiilliin/stock-rebalancer-aws:latest"
VOLUME="stock-rebalancer-main9-state"
LOG_GROUP="/REPLACE_WITH_CLOUDWATCH_LOG_GROUP"

stop_instance() {
    EXIT_CODE=$?
    trap - EXIT
    echo "===== MAIN9 FINISHED ====="
    echo "Exit code: $EXIT_CODE"
    date
    aws ec2 stop-instances --instance-ids "$INSTANCE_ID" --region "$AWS_REGION" \
        || echo "WARNING: Failed to stop EC2"
    exit "$EXIT_CODE"
}
trap stop_instance EXIT

echo "===== MAIN9 START ====="
date
sudo docker volume create "$VOLUME"
sudo docker pull "$IMAGE"

timeout --signal=TERM --kill-after=60s 45m \
    sudo docker run --rm \
    --log-driver=awslogs \
    --log-opt awslogs-region="$AWS_REGION" \
    --log-opt awslogs-group="$LOG_GROUP" \
    --log-opt awslogs-create-group=false \
    --log-opt awslogs-stream=main9-plan-$(date +%Y%m%d-%H%M%S) \
    --env-file /home/ubuntu/.env \
    -e TOSS_DRY_RUN=true \
    -e TOSS_ENABLE_ORDERS=false \
    -v "$VOLUME:/var/lib/stock-rebalancer" \
    --entrypoint /app/.venv/bin/python \
    "$IMAGE" -B /app/main.py main9-live-plan \
    --state-dir /var/lib/stock-rebalancer/main9

echo "Main9 plan completed successfully."
```

The script stops the instance after the planning run, even if planning fails. It requires an existing CloudWatch log group and permission to stop the instance. Toss API access requires the caller's registered IP; Yahoo Finance supplies adjusted daily historical prices.

## Offline research

```powershell
uv run python -B main.py main9 --snapshot examples/mock.json --market examples/market.json --state-dir main9_state/demo --start 2019-01-02 --as-of 2019-02-08
```

The offline command uses a fixture snapshot, historical returns, and a separate state folder. It does not access the actual account or submit orders. Unlike the live planner, this research fixture tracks only on policy decision days. See `tools/main9_offline.py` for checkpoint/market fixture preparation.

The old no-argument entry point is a separate weekly M7/M8 utility-mix model. It is retained for legacy compatibility and must not be used to run Main9.

## Tests

```powershell
uv run python -B -m unittest discover -s tests -v
```

Tests use fixtures and mocked broker submission; no real trades are placed. Never commit credentials, real account data, state files, or receipts.

## API reference

- [Toss Securities Open API guide](https://developers.tossinvest.com/)
