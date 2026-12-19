# Simple CRRA Rebalancer

CRRA 효용함수를 기준으로 자산 비중을 탐색하고, 주간 리밸런싱 백테스트를 수행하는 Python 프로젝트입니다. Yahoo Finance의 최근 3년 일별 종가 수익률을 사용하며, 내려받은 데이터는 `cache/`에 저장합니다.

## 주요 기능

- gamma에 따른 최적 자산 비중 탐색
- 매주 시작 전에 관측 가능한 과거 수익률만으로 weight 계산
- 주간 weight를 Kalman filter로 보정하고 다음 주 업데이트까지 적용
- 주간 리밸런싱 백테스트 및 누적 자산 가치·drawdown 시각화
- 백테스트 지표: 누적 수익률, CAGR, 연환산 변동성, 무위험수익률 0 기준 Sharpe ratio, 최대 낙폭

## 실행

Python 3.14 이상과 [uv](https://docs.astral.sh/uv/)를 사용합니다.

```powershell
uv sync
uv run main0  # gamma=8의 주간 weight와 Kalman-filtered weight 출력
uv run main1  # gamma 1~10 백테스트 지표 및 최신 weight 비교
uv run main2  # gamma=8 백테스트 그래프
uv run main3  # gamma 5, 8, 10의 백테스트 그래프 비교
```

<img width="1200" height="800" alt="Figure_1" src="https://github.com/user-attachments/assets/a0f9dcf4-d4de-4dc1-a943-8851535dde25" />

## 참고

- 주간 최적화는 해당 주 시작 시점 이전의 데이터만 사용합니다.
- 주초에 weight를 재조정하고 주중에는 보유 자산 비중이 변하는 방식으로 백테스트합니다.
- 샘플링 기반 최적화 결과는 근사치입니다.
- 거래 수수료, 세금, 슬리피지는 백테스트에 포함하지 않습니다.
