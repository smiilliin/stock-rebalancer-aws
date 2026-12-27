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

### EC2 Main9 read-only plan example

This example runs only `main9-live-plan`; it does not submit orders. Replace the instance ID, AWS region, and CloudWatch log group with your own values before use. It uses a separate Docker volume for Main9 state and keeps Toss credentials in `/home/ubuntu/.env`.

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

    aws ec2 stop-instances \
        --instance-ids "$INSTANCE_ID" \
        --region "$AWS_REGION" \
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
    "$IMAGE" \
    -B /app/main.py main9-live-plan \
    --read-only \
    --state-dir /var/lib/stock-rebalancer/main9

echo "Main9 plan completed successfully."
```

## API reference

- [Toss Securities Open API guide](https://developers.tossinvest.com/)

Toss account and order endpoints require `X-Tossinvest-Account`.


## Main9 A안 + Main23 로컬 모의 계획

**반드시 main9 인수를 지정합니다.** 인수가 없는 기존 실행은 M7/M8 경로이며 실주문 설정의 영향을 받습니다. main9는 .env 및 브로커 모듈 로드 전에 별도로 종료하며 주문 전송, 자격증명, API 조회가 없습니다. JSON proposals는 검토용입니다.

```powershell
.venv/Scripts/python.exe -B main.py main9 --snapshot examples/mock.json --market examples/market.json --state-dir main9_state/demo --start 2019-01-02 --as-of 2019-02-08
.venv/Scripts/python.exe -B -m unittest discover -s tests -v
```

- examples/mock.json은 가상의 수량·가격입니다. 모든 계좌 보유를 누락이나 사전 필터 없이 holdings에 넣습니다. V, KO, LIN, KMI, TMO, BOXX 외 키는 수량과 관계없이 종목명을 출력하고 실패합니다. 매도 가능 수량 sellable과 총 quantity를 별도로 입력합니다. USD는 usd 필드에만 기입하고, 금액 및 수량은 십진 문자열을 권장합니다. 미결·부분 체결은 open_orders에 포함하며 미정산이면 settled=false입니다. 둘 중 하나라도 해당하면 중단합니다.
- --as-of는 사용자가 확인한 미국 거래일 종가 기준입니다. 계좌와 6종목 모두 같은 날짜의 양수 USD 시세가 필요합니다. 장중 지연, 실제 거래일, 계좌 누락 및 체결 여부는 자동 조회하지 않습니다. 파일 입력자가 확인해야 합니다. 과거일 재현도 허용하므로 현재 시각 대비 신선도를 보장하지 않습니다.
- --start는 시장 파일의 첫 세션(월 첫 거래일)입니다. 기존 보유와 독립적으로 직전 종가에 위험주 각 16%, BOXX 20%로 시작합니다. 매일 조정수익률과 BOXX 연 3% 연속복리 대용치로 드리프트합니다. BOXX 하한은 없습니다. 실제 모의 평가에서는 BOXX 시세를 사용합니다. 월초 및 이후 5거래일 간격으로 종가 반영 후 t=0,5/252,…로 계산합니다. 월초에 t를 초기화합니다. 매번 시작일부터 재생하므로 누락 기간의 정책은 가상계좌에만 반영됩니다. 요청일이 정책일일 때만 최신 목표와의 차이를 계획합니다.
- main9_plan/__init__.py의 가정은 종목별 NAV 대비 절대 차이 **0.25%p 초과** 시 전체 차이 추적, 최소 $1, 수수료 10bp, USD 유보 $0.01입니다. 증권사 확정 조건이 아닙니다. 미조정 차이는 다음 정책일에 자연 상쇄되거나 누적됩니다. 매도 가능분은 소수 6자리 절사, 매도가 있으면 매도만 표시합니다. 예상 매각대금은 사용하지 않습니다. 매수는 보유 USD 내 비용 포함 비례 축소 후 센트 절사 및 최소액 재검사합니다. 잔금은 USD입니다. 제안은 체결로 간주하지 않으며 다음 정책일에 새 정산 스냅샷이 필요합니다.
- 모의 계좌별로 전용 main9_state 하위 디렉터리를 사용합니다. shadow.json v1은 입력 지문과 최신 목표 및 제안을 임시 파일에서 원자 교체합니다. 같은 날짜 동일 입력은 기존 결과만 반환합니다. 같은 날 입력 교체, 과거로 역행, 기존 시장 이력 변경은 거부합니다. writer.lock 잔존 시 다른 프로세스 종료와 마지막 저장 결과를 확인한 후 수동 복구합니다. 상태 파일과 입력은 민감할 수 있으므로 공유하지 마세요.

### 오프라인 자료 준비와 대조

실행 패키지에는 NumPy와 pickle 없는 고정 체크섬 a.npz만 필요합니다. Dockerfile은 패키지를 복사합니다. 컨테이너 사용 시 예제와 자료는 읽기 전용 별도 마운트, 상태는 /var/lib/stock-rebalancer/main9_state 아래 별도 경로로 지정합니다. 이미지 빌드와 배포는 별도입니다.

아래는 신뢰하는 연구 체크아웃과 해당 Python 환경에서만 사용하는 준비 명령입니다. 첫 명령은 저장된 월별 추정치로 전체 경로 및 PyTorch 대조, 두 번째는 예제 재계산입니다. --export를 추가하면 고정된 A안 체크포인트를 검사하고 모델과 테스트 벡터를 재생성합니다. 체크섬이 달라지면 자동 승인하지 않습니다.

```powershell
$p = '../economic_theory_study/ou-hjb'
& "$p/.venv/Scripts/python.exe" -B tools/main9_offline.py $p
& "$p/.venv/Scripts/python.exe" -B tools/main9_offline.py $p --start 2019-01-02 --end 2019-02-08 --output examples/market.json
```

기본 자료는 results/main9/adjusted_prices.csv입니다. 다른 기간은 --prices 조정종가CSV(date,V,KO,LIN,KMI,TMO)와 --calendar 별도확인거래일CSV(date)를 함께 지정합니다. 시작 직전 253개 종가부터 종료일까지 필요합니다. 월 첫 세션을 제외한 직전 252개 일수익률로 기존 Bayesian-GARCH를 재계산합니다. 월별 연율 총수익률 평균과 공분산 상삼각(대각 포함 행 순서)을 저장된 중심과 척도로 정규화합니다. 가치함수의 비중 미분과 경계 투영 후 연간 제어에 5/252를 곱합니다. 생성된 시장 파일은 신뢰된 입력이어야 합니다. 실행기는 추정 기준일과 세션 누락을 검사하지만 달력 자체 오류나 외부에서 조작한 계수까지 검증할 수 없습니다.
