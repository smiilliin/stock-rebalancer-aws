# STOCK-REBALANCER-AWS KIS Rebalancer

한국투자증권 Open API로 국내 상장 ETF를 QSXI-ISA 목표 비중에 맞춰 리밸런싱합니다. GARCH/KALMAN 모델을 사용합니다.

## 설정

`.env`에 한국투자증권 Open API 앱 키와 계좌 정보를 설정합니다. 계좌번호는 `8자리-2자리` 또는 10자리로 입력합니다.

```dotenv
KIS_APP_KEY=발급받은_APP_KEY
KIS_APP_SECRET=발급받은_APP_SECRET
KIS_ACCOUNT=12345678-01
KIS_ENV=demo
KIS_DRY_RUN=true
KIS_ENABLE_ORDERS=false
```

`KIS_ENV=demo`는 모의투자, `real`은 실전 환경입니다. 처음에는 모의 환경과 드라이런으로 잔고·시세·주문계획을 확인하세요. 모의 주문을 제출하려면 `KIS_DRY_RUN=false`와 `KIS_ENABLE_ORDERS=true`가 모두 필요합니다. 실전 주문은 `KIS_ENV=real`까지 명시해야 하며, 같은 두 주문 설정도 켜야 합니다.

```bash
uv run python main.py
```


## AWS Lambda (GARCH/Kalman 리밸런싱)

`lambda_function.py`는 현재 계좌의 보유 종목과 평가액 비중을 전략의 시작 비중으로 삼고, 해당 티커들의 GARCH/Kalman 모델로 목표 비중과 주문계획을 계산합니다. 관측값이 이벤트에 없으면 KIS 국내주식 분봉/일봉 API에서 데이터를 가져와 `realized_returns`, `realized_variances`, 마지막 구간의 `realized_daily_returns`를 계산합니다. 직접 입력한 관측값도 테스트용으로 사용할 수 있습니다. 구간 예측값, 업데이트된 GARCH/Kalman 모델 상태, EWMA 위험 상태, 거래일(KST)과 다음에 처리할 구간 번호는 DynamoDB에 저장합니다. `interval_index`를 이벤트에서 생략하면 DynamoDB의 다음 구간 번호를 사용하며, 새 거래일에는 0부터 다시 시작합니다. 해당 구간의 처리가 성공한 뒤에만 다음 번호로 진행하고, 4번 구간까지 완료한 날에는 중복 실행을 거부합니다.

주문 제출은 안전을 위해 기본 비활성화되어 있습니다. 계획만 확인하려면 `KIS_DRY_RUN=true` (기본값), `KIS_ENABLE_ORDERS=false` (기본값)로 둡니다. 모의 주문은 `KIS_DRY_RUN=false`, `KIS_ENABLE_ORDERS=true`, `KIS_ENV=demo`를 모두 명시해야 합니다. 실전 주문은 `KIS_ENV=real`과 함께 `KIS_DRY_RUN=false`, `KIS_ENABLE_ORDERS=true`를 모두 명시해야 합니다. Lambda는 매도 주문을 먼저 제출하고 체결을 최대 90초 확인한 뒤, 잔고·가격·주문가능 현금을 다시 조회해 매수 수량을 계산합니다. 매도 체결을 확인하지 못하거나 잔고상 추가 매도가 필요하면 매수하지 않습니다. 주문 실행 중 Lambda가 실패하거나 매도 확인이 안 된 상태는 DynamoDB에 unresolved 상태로 남으며, KIS 주문/잔고를 수동 확인하기 전까지 다음 interval 처리를 거부합니다. 이때 재실행하기 전에 체결 여부를 반드시 확인하세요. 확인 후 해당 구간을 완료한 것으로 처리하려면 DynamoDB `state` JSON 문자열의 `expected_interval_index`를 `pending_expected_interval_index` 값으로 바꾸고 `execution_status`를 `submitted`로 바꾼 뒤 `pending_expected_interval_index`를 제거하세요. Lambda timeout은 sell 체결확인 대기(최대 90초)보다 길게 설정해야 합니다.

Lambda 이미지 빌드에는 두 프로젝트가 같은 워크스페이스에 있어야 합니다. 이미지에 포함된 `trained_models.json`은 사전 학습 모델이며, 현재 계좌의 티커와 맞는 모델이 없더라도 handler는 중단하지 않고 해당 티커를 실행 중 학습합니다. 소스의 `garch_kalman_rebanalcer/trained_models.json`은 샘플 모델이고, 월간 workflow가 생성하는 루트 `trained_models.json`을 이미지에 포함하는 것을 권장합니다.

워크스페이스 루트에서 모델 파일을 준비한 뒤 컨테이너 이미지를 빌드합니다.

```powershell
docker build --platform linux/amd64 `
  --build-arg GARCH_MODEL_FILE=trained_models.json `
  -f Dockerfile `
  -t stock-rebalancer-lambda .
```

이미지를 ECR에 올려 Lambda 컨테이너 이미지로 배포하고, Lambda 환경변수에 `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCOUNT`, `KIS_ENV`, `DYNAMODB_TABLE_NAME`, `KIS_DRY_RUN`, `KIS_ENABLE_ORDERS`를 설정합니다. 처음에는 `KIS_ENV=demo`, `KIS_DRY_RUN=true`, `KIS_ENABLE_ORDERS=false`로 계획을 검증하세요. DynamoDB 테이블은 문자열 파티션 키 `portfolio_id`로 생성하고, Lambda 실행 역할에 해당 테이블의 `dynamodb:GetItem` 및 `dynamodb:PutItem` 권한을 부여하세요. 상태 항목의 `portfolio_id`는 계좌번호의 SHA-256 해시이며, 토큰 항목은 `kis-token:<환경·앱 키 해시>` 형식입니다. 토큰도 bearer 자격증명이므로 테이블 접근 권한을 Lambda 역할 등 필요한 주체로 제한하세요. 계좌 보유 종목에 맞는 이미지 모델이 있으면 그 모델을 사용하고, 빠진 종목만 Yahoo Finance 최근 700일 데이터로 즉시 학습합니다. 새 모델 캐시는 Lambda의 `/tmp`에 임시 보관되고, 처리 완료된 모델 상태는 DynamoDB에 저장됩니다. fallback 학습이 가능하도록 Lambda에 인터넷 egress를 제공하고, sell 체결확인(최대 90초)과 누락 종목 학습을 고려해 Lambda timeout을 최대 900초로 설정하세요. 선택 환경변수 `YAHOO_TICKER_SUFFIX`는 `.KS` (기본값) 또는 `.KQ`로 설정합니다.

단계별 진행 로그를 보려면 Lambda의 **Configuration → Monitoring and operations tools → Logging configuration**에서 **Application log level**을 `INFO`로 설정하세요. 컨테이너 이미지를 새로 빌드·푸시한 뒤 Lambda 함수도 새 이미지로 업데이트해야 변경 사항이 적용됩니다.

상세 계산 로그는 `rebalance_observations`, `rebalance_allocation`, `rebalance_order_plan`, `rebalance_execution` 이벤트로 기록됩니다. 모든 이벤트에 종목코드와 종목명 목록 및 `symbol_names` 매핑을 포함하고, 종목별 관측 수익률·분산, 리스크 신호와 목표 비중, 주문 계획과 제출 결과를 기록합니다. 계좌번호와 인증정보는 기록하지 않습니다. 보유/주문 정보가 포함되므로 CloudWatch Logs 접근 권한과 보존 기간을 제한하세요.

EventBridge Scheduler는 같은 Lambda 함수를 직접 호출할 수 있습니다. 이벤트에 `interval_index`와 관측값을 넣지 않으면 Lambda가 DynamoDB에서 다음 구간 번호를 확인하고 KIS API에서 데이터를 가져옵니다. AWS Scheduler에는 `Asia/Seoul` 시간대로 다음 4개 일정을 만들고 각 일정의 입력은 `{}`로 설정합니다. KIS 데이터 준비 지연을 고려해 각 구간 경계 이후 약 5분 뒤에 실행합니다. 기존 DynamoDB 상태에 `session_date`가 없는 첫 배포 호출은 해당 날짜의 구간 0부터 다시 시작합니다.

| 구간 | Scheduler 실행 시각 (KST) |
|---|---:|
| 0 | 10:43 |
| 1 | 12:20 |
| 2 | 13:58 |
| 3 | 15:35 |

평일에만 실행하고 재시도 횟수/최대 이벤트 수명을 짧게 설정하세요. KIS 분봉 API는 당일 데이터만 제공하므로, 실패한 호출이 다음 거래일에 재시도되어 이전 날짜의 구간으로 처리되지 않게 해야 합니다. Scheduler 실행 역할에는 대상 Lambda의 `lambda:InvokeFunction` 권한이 필요합니다. Lambda 실행 역할에는 기존 DynamoDB `GetItem`/`PutItem` 권한이 필요하며, Lambda를 VPC 안에 배포했다면 NAT 등을 통한 인터넷 egress도 설정해야 합니다. 주문은 먼저 `KIS_DRY_RUN=true`, `KIS_ENABLE_ORDERS=false`로 검증하세요.

수동 테스트 또는 외부에서 계산한 관측값을 넣고 싶으면 이벤트에 `interval_index`, 각 종목의 `realized_returns`, `realized_variances`를 전달할 수 있습니다. 마지막 구간(index 3)에는 `realized_daily_returns`도 필요합니다.

```json
{
  "interval_index": 0,
  "realized_returns": {"005930": 0.002},
  "realized_variances": {"005930": 0.0001}
}
```

이 관측치 입력은 GARCH/Kalman 코드의 기존 4구간 데이터 형식을 따릅니다. KIS 잔고/매수가능조회/현금주문 API 경로와 TR ID는 [KIS Developers 공식 포털](https://apiportal.koreainvestment.com/) 및 [한국투자증권 공식 Open API 샘플의 잔고조회](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_balance/inquire_balance.py), [매수가능조회](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_psbl_order/inquire_psbl_order.py), [현금주문](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/order_cash/order_cash.py)를 참고합니다. API 샘플은 매수가능현금에 미수 없는 매수금액 `nrcvb_buy_amt`를 사용하고, 매수가능조회는 1회 최대 1건으로 안내합니다.

KIS 접근토큰은 [공식 인증 샘플](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/kis_auth.py)처럼 만료시각과 함께 저장해 재사용합니다. 공식 [토큰 오류 안내](https://github.com/koreainvestment/open-trading-api#문제-해결-가이드)는 발급 제한을 분당 1회로 설명하므로 “하루 한 개만 발급”으로 단정하기보다 유효한 토큰을 불필요하게 재발급하지 않는 방식으로 관리합니다. Lambda는 실행 컨테이너가 바뀌어도 재사용할 수 있도록 아래 DynamoDB 테이블에 환경 및 앱 키 해시별 토큰을 보관하고, 만료 후 발급은 동시 실행 간 잠금으로 직렬화합니다.

## 월간 모델 학습 및 ECR 이미지 배포

`.github/workflows/train-and-release-image.yaml`은 매월 2일 06:00 KST에 실행됩니다. 사전 학습할 티커 목록이 있으면 Yahoo Finance 최근 700일 데이터를 학습하고, 모델을 Docker 이미지에 포함해 ECR에 `latest`와 날짜별 태그로 푸시합니다. 목록이 비어 있으면 사전 학습만 건너뛰고, 빈 모델 목록을 이미지에 넣어 release합니다. Lambda 호환을 위해 `linux/amd64` 단일 플랫폼으로 빌드하고 Buildx provenance를 비활성화합니다. 이 목록은 실행 시점의 계좌 티커를 제한하지 않습니다. Lambda는 실제 계좌 보유 종목으로 리밸런싱하며, 이미지에 모델이 없는 티커는 실행 중 학습합니다. 이 GitHub workflow는 Lambda를 호출하거나 주문을 제출하지 않고 새 이미지를 release하기만 합니다. 목록이 설정되어 있을 때 사전 학습에 실패하면 이미지도 푸시되지 않습니다.

GitHub 저장소 설정에서 다음을 지정합니다.

- **Secret**: `AWS_ROLE_ARN` (GitHub Actions OIDC가 맡을 IAM 역할)
- **Variables**: 필수 `AWS_REGION`, `ECR_REPOSITORY`; 선택 `TRAINING_TICKERS` (쉼표 구분 KIS 종목 코드, 예: `005930,000660`; 비워두면 사전 학습 생략), `YAHOO_TICKER_SUFFIX` (기본 `.KS`, KOSDAQ 종목만 있으면 `.KQ`)

수동 `workflow_dispatch` 실행에서는 `training_tickers` 입력으로 저장소 변수의 사전 학습 목록을 덮어쓸 수 있습니다. 정기 실행은 저장소 변수 `TRAINING_TICKERS`를 사용합니다. AWS 장기 access key/token을 workflow 입력으로 전달하지 않습니다. OIDC가 단기 AWS 자격증명을 발급하므로 IAM 역할의 신뢰 정책과 ECR push 권한을 설정하고, ECR 저장소는 미리 생성해야 합니다. 이 저장소에서 GitHub가 발급한 현재 OIDC `sub`는 `repo:smiilliin@121614843/stock-rebalancer-aws@1483415431:ref:refs/heads/master`입니다. IAM 역할의 `token.actions.githubusercontent.com:sub` 조건은 workflow 실행 로그에 나온 값과 정확히 일치해야 합니다. 사전 학습 티커를 Yahoo Finance에서 조회할 수 없거나 학습 가능한 이력이 부족하면 workflow가 실패합니다.

ECR에 새 이미지가 올라와도 이미 생성된 Lambda 함수가 자동으로 새 이미지 digest로 바뀌지는 않습니다. 현재 workflow는 이미지 release까지만 수행하며, Lambda 코드 업데이트는 별도 배포 단계입니다. workflow 자체는 Lambda 호출이나 주문 제출을 실행하지 않습니다.
