import hashlib
import json
import logging
import math
import os
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from config import REBALANCE_THRESHOLD, SYMBOL_LABELS, format_symbol
from kis_client import KISClient
from main import BUY_CASH_BUFFER, calculate_orders, wait_for_full_sells
from market_observations import build_realized_observations

_LOGGER = logging.getLogger(__name__)
_DEPLOYED_GARCH_DIR = Path(__file__).with_name("garch")
_PACKAGED_GARCH_SOURCE_DIR = Path(__file__).with_name("garch_kalman_rebanalcer")
_LOCAL_GARCH_DIR = Path(__file__).parents[1] / "garch_kalman_rebanalcer"
_TOKEN_CACHE_WAIT_SECONDS = 180
_TOKEN_CACHE_LOCK_SECONDS = 180
_KOREA_TIMEZONE = ZoneInfo("Asia/Seoul")
_INTERVAL_COUNT = 4


@contextmanager
def _log_stage(name):
    started_at = time.monotonic()
    _LOGGER.info("stage=%s status=start", name)
    try:
        yield
    except Exception:
        _LOGGER.exception(
            "stage=%s status=error duration_ms=%.0f",
            name,
            (time.monotonic() - started_at) * 1000,
        )
        raise
    else:
        _LOGGER.info(
            "stage=%s status=done duration_ms=%.0f",
            name,
            (time.monotonic() - started_at) * 1000,
        )


def _ensure_garch_runtime_path():
    for candidate in (
        _DEPLOYED_GARCH_DIR,
        _PACKAGED_GARCH_SOURCE_DIR,
        _LOCAL_GARCH_DIR,
    ):
        if candidate.is_dir():
            candidate_path = str(candidate)
            if candidate_path not in sys.path:
                sys.path.insert(0, candidate_path)
            return
    raise RuntimeError("GARCH runtime modules were not found")


def _load_garch_runtime():
    _ensure_garch_runtime_path()

    from model_store import load_trained_models, save_trained_models
    from portfolio import PortfolioRiskAllocator, PortfolioRiskConfig

    return (
        load_trained_models,
        save_trained_models,
        PortfolioRiskAllocator,
        PortfolioRiskConfig,
    )


def _load_garch_training_runtime():
    _ensure_garch_runtime_path()

    from market_data import fetch_yahoo_data
    from model_store import save_trained_models
    from trainer import train_universe

    return fetch_yahoo_data, train_universe, save_trained_models


def _get_state_table():
    table_name = os.getenv("DYNAMODB_TABLE_NAME")
    if not table_name:
        raise RuntimeError("DYNAMODB_TABLE_NAME must be configured")

    import boto3

    return boto3.resource("dynamodb").Table(table_name)


class DynamoDBTokenCache:
    def __init__(self, table):
        self.table = table

    @staticmethod
    def _item_key(cache_key):
        return f"kis-token:{cache_key}"

    def _read(self, item_key):
        response = self.table.get_item(
            Key={"portfolio_id": item_key},
            ConsistentRead=True,
        )
        return response.get("Item")

    @staticmethod
    def _valid_token(item):
        if not item:
            return None
        token = item.get("access_token")
        expires_at = item.get("expires_at")
        if (
            not isinstance(token, str)
            or not token
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, (int, float, Decimal))
            or expires_at <= Decimal(str(time.time()))
        ):
            return None
        return token, float(expires_at)

    def _release_lock(self, item_key, lock_id):
        try:
            self.table.put_item(
                Item={
                    "portfolio_id": item_key,
                    "lock_id": lock_id,
                    "lock_expires_at": 0,
                },
                ConditionExpression="lock_id = :lock_id",
                ExpressionAttributeValues={":lock_id": lock_id},
            )
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            pass

    def get_or_create(self, cache_key, create_token):
        item_key = self._item_key(cache_key)
        deadline = time.monotonic() + _TOKEN_CACHE_WAIT_SECONDS
        while True:
            cached = self._valid_token(self._read(item_key))
            if cached is not None:
                return cached
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Timed out waiting for the KIS token cache")

            lock_id = uuid.uuid4().hex
            now = time.time()
            dynamodb_now = Decimal(str(now))
            try:
                self.table.put_item(
                    Item={
                        "portfolio_id": item_key,
                        "lock_id": lock_id,
                        "lock_expires_at": Decimal(
                            str(now + _TOKEN_CACHE_LOCK_SECONDS)
                        ),
                    },
                    ConditionExpression=(
                        "attribute_not_exists(portfolio_id) OR "
                        "attribute_not_exists(lock_expires_at) OR "
                        "lock_expires_at < :now"
                    ),
                    ExpressionAttributeValues={":now": dynamodb_now},
                )
            except self.table.meta.client.exceptions.ConditionalCheckFailedException:
                time.sleep(min(0.25, remaining))
                continue

            try:
                token, expires_at = create_token()
                if (
                    not isinstance(token, str)
                    or not token
                    or isinstance(expires_at, bool)
                    or not isinstance(expires_at, (int, float, Decimal))
                    or expires_at <= Decimal(str(time.time()))
                ):
                    raise RuntimeError("KIS token endpoint returned an invalid token")
                self.table.put_item(
                    Item={
                        "portfolio_id": item_key,
                        "access_token": token,
                        "expires_at": Decimal(str(expires_at)),
                    },
                    ConditionExpression="lock_id = :lock_id",
                    ExpressionAttributeValues={":lock_id": lock_id},
                )
                return token, float(expires_at)
            except Exception:
                self._release_lock(item_key, lock_id)
                raise


def _portfolio_id(account):
    return hashlib.sha256(account.encode("ascii")).hexdigest()


def _load_portfolio_state(table, portfolio_id):
    response = table.get_item(
        Key={"portfolio_id": portfolio_id},
        ConsistentRead=True,
    )
    item = response.get("Item")
    if item is None:
        return 0, None

    raw_version = item.get("version")
    try:
        version = int(raw_version)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RuntimeError("DynamoDB portfolio state has an invalid version") from exc
    if isinstance(raw_version, bool) or version < 1 or version != raw_version:
        raise RuntimeError("DynamoDB portfolio state has an invalid version")
    state = json.loads(item["state"])
    if not isinstance(state, dict):
        raise RuntimeError("DynamoDB portfolio state must be a JSON object")
    return version, state


def _save_portfolio_state(table, portfolio_id, expected_version, state):
    item = {
        "portfolio_id": portfolio_id,
        "version": expected_version + 1,
        "state": json.dumps(state, allow_nan=False, separators=(",", ":")),
    }
    if expected_version == 0:
        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(portfolio_id)",
        )
    else:
        table.put_item(
            Item=item,
            ConditionExpression="#version = :expected_version",
            ExpressionAttributeNames={"#version": "version"},
            ExpressionAttributeValues={":expected_version": expected_version},
        )


def _serialize_models(models, save_models):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "models.json"
        save_models(models, path)
        return path.read_text(encoding="utf-8")


def _deserialize_models(serialized, model_loader):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "models.json"
        path.write_text(serialized, encoding="utf-8")
        return model_loader(path)


def _environment_flag(name, default):
    value = os.getenv(name, default).lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _number(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _log_rebalance_event(event_name, context, *, symbols=(), **fields):
    position_names = (
        {
            symbol: position.get("name")
            for symbol, position in symbols.items()
            if isinstance(position, dict)
        }
        if isinstance(symbols, dict)
        else {}
    )
    symbol_names = {
        symbol: position_names.get(symbol) or SYMBOL_LABELS.get(symbol, symbol)
        for symbol in sorted(set(symbols))
    }
    record = {
        "event": event_name,
        "request_id": getattr(context, "aws_request_id", None),
        "symbols": [
            {"symbol": symbol, "name": symbol_names[symbol]}
            for symbol in symbol_names
        ],
        "symbol_names": symbol_names,
        **fields,
    }
    _LOGGER.info("rebalance event", extra=record)


def _session_date(event):
    value = event.get("session_date")
    if value is None:
        return datetime.now(_KOREA_TIMEZONE).date().isoformat()
    if not isinstance(value, str):
        raise ValueError("session_date must be an ISO date in Asia/Seoul")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("session_date must be an ISO date in Asia/Seoul") from exc
    if parsed.isoformat() != value:
        raise ValueError("session_date must be an ISO date in Asia/Seoul")
    return value


def _expected_interval_for_session(persisted_state, session_date):
    if persisted_state is None:
        return 0, True

    saved_session_date = persisted_state.get("session_date")
    if saved_session_date is None:
        return 0, True
    try:
        saved_date = date.fromisoformat(saved_session_date)
        requested_date = date.fromisoformat(session_date)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "DynamoDB portfolio state has an invalid session_date"
        ) from exc

    if saved_date > requested_date:
        raise ValueError(
            f"Cannot process session_date {session_date} before saved session "
            f"{saved_session_date}"
        )
    if saved_date < requested_date:
        return 0, True
    if persisted_state.get("session_complete") is True:
        raise ValueError(f"All intervals have already been processed for {session_date}")

    expected = persisted_state.get("expected_interval_index")
    if (
        isinstance(expected, bool)
        or not isinstance(expected, int)
        or expected not in range(_INTERVAL_COUNT)
    ):
        raise RuntimeError(
            "DynamoDB portfolio state has an invalid expected_interval_index"
        )
    return expected, False


def _validate_observations(event, tickers, default_interval_index=None):
    interval_index = event.get("interval_index", default_interval_index)
    if isinstance(interval_index, str):
        try:
            interval_index = int(interval_index.strip())
        except ValueError:
            pass
    if (
        isinstance(interval_index, bool)
        or not isinstance(interval_index, int)
        or interval_index not in range(_INTERVAL_COUNT)
    ):
        raise ValueError(
            "interval_index must be an integer from 0 to 3; "
            f"got {event.get('interval_index')!r}"
        )

    observations = {"interval_index": interval_index}
    for field in ("realized_returns", "realized_variances"):
        values = event.get(field)
        if not isinstance(values, dict):
            raise ValueError(f"{field} must be an object keyed by ticker")
        missing = sorted(set(tickers) - set(values))
        if missing:
            raise ValueError(f"{field} is missing tickers: {', '.join(missing)}")
        observations[field] = {
            ticker: _number(values[ticker], f"{field}.{ticker}") for ticker in tickers
        }
    if any(value < 0 for value in observations["realized_variances"].values()):
        raise ValueError("realized_variances must be non-negative")

    daily_returns = event.get("realized_daily_returns")
    if interval_index == 3:
        if not isinstance(daily_returns, dict):
            raise ValueError("realized_daily_returns is required after interval 3")
        missing = sorted(set(tickers) - set(daily_returns))
        if missing:
            raise ValueError(
                "realized_daily_returns is missing tickers: " + ", ".join(missing)
            )
        observations["realized_daily_returns"] = {
            ticker: _number(daily_returns[ticker], f"realized_daily_returns.{ticker}")
            for ticker in tickers
        }

    return observations


def load_or_train_models_for_holdings(
    positions,
    model_path,
    cache_path,
    *,
    model_loader,
    training_runtime_loader,
    yahoo_suffix=".KS",
):
    cached_models = {}
    cache_path = Path(cache_path)
    if cache_path.is_file():
        cached_models = model_loader(cache_path)

    try:
        pretrained_models = model_loader(model_path)
    except FileNotFoundError:
        _LOGGER.warning("Pretrained model file not found: %s", model_path)
        pretrained_models = {}

    models = dict(cached_models)
    models.update(pretrained_models)
    missing = sorted(set(positions) - set(models))
    if not missing:
        return {ticker: models[ticker] for ticker in positions}

    if yahoo_suffix not in {".KS", ".KQ"}:
        raise ValueError("YAHOO_TICKER_SUFFIX must be '.KS' or '.KQ'")
    if any(not ticker or "." in ticker for ticker in missing):
        raise ValueError("Expected KIS ticker codes without Yahoo suffixes")

    _LOGGER.info(
        "Training missing GARCH models for holdings: %s",
        ", ".join(format_symbol(ticker) for ticker in missing),
    )
    fetch_yahoo_data, train_universe, save_trained_models = training_runtime_loader()
    yahoo_to_kis = {f"{ticker}{yahoo_suffix}": ticker for ticker in missing}
    yahoo_data = fetch_yahoo_data(tuple(yahoo_to_kis), lookback_days=700)
    if set(yahoo_data) != set(yahoo_to_kis):
        raise RuntimeError(
            "Historical data did not include every missing account holding"
        )
    training_data = {
        yahoo_to_kis[yahoo_ticker]: ticker_data
        for yahoo_ticker, ticker_data in yahoo_data.items()
    }
    newly_trained = train_universe(training_data)
    if set(newly_trained) != set(missing):
        raise RuntimeError("Training did not produce every missing account model")

    cached_models.update(newly_trained)
    save_trained_models(
        cached_models,
        cache_path,
        metadata={
            "source": "lambda_fallback_training",
            "yahoo_ticker_suffix": yahoo_suffix,
            "training_tickers": sorted(cached_models),
        },
    )
    models.update(newly_trained)
    return {ticker: models[ticker] for ticker in positions}


def build_order_plan(
    positions,
    target_weights,
    prices,
    open_orders,
    orderable_cash,
    *,
    portfolio_equity=None,
):
    market_values = {
        ticker: _number(position.get("market_value", 0), f"{ticker}.market_value")
        for ticker, position in positions.items()
    }
    if any(value < 0 for value in market_values.values()):
        raise RuntimeError("Negative holding value; aborting")
    total_invested = sum(market_values.values())
    if total_invested <= 0:
        raise RuntimeError("No invested assets to allocate")
    allocation_equity = (
        total_invested
        if portfolio_equity is None
        else _number(portfolio_equity, "portfolio_equity")
    )
    if allocation_equity <= 0:
        raise RuntimeError("Invalid portfolio equity")

    cash = _number(orderable_cash, "orderable_cash")
    if cash < 0:
        raise RuntimeError("Negative orderable cash; aborting")

    orders = calculate_orders(
        positions,
        target_weights,
        prices,
        open_orders,
        portfolio_equity=allocation_equity,
    )

    buy_budget = cash * (1 - BUY_CASH_BUFFER)
    initial_buy_budget = buy_budget
    for order in orders:
        if order["action"] != "BUY":
            continue

        desired_qty = order["qty"]
        affordable_qty = math.floor(max(0.0, buy_budget) / order["price"])
        order["target_qty"] = desired_qty
        order["qty"] = min(desired_qty, affordable_qty)
        order["estimated_cost"] = order["qty"] * order["price"]
        buy_budget -= order["estimated_cost"]

        if order["qty"] == 0:
            order["action"] = "BUY BLOCKED (orderable cash)"
        elif order["qty"] < desired_qty:
            order["action"] = "BUY LIMITED (orderable cash)"

    return {
        "invested_assets": total_invested,
        "orderable_cash": cash,
        "buy_budget": initial_buy_budget,
        "orders": orders,
    }


def _submit_rebalance_orders(client, positions, target_weights, plan):
    submitted = []
    sells = [
        order
        for order in plan["orders"]
        if order["action"] == "SELL" and order["qty"] > 0
    ]
    for order in sells:
        client.submit_market_order(order["symbol"], "SELL", order["qty"])
        submitted.append(
            {"symbol": order["symbol"], "side": "SELL", "qty": order["qty"]}
        )

    if sells:
        if not wait_for_full_sells(client, sells, positions):
            return submitted, "sell_fill_unconfirmed", plan

        positions = client.account_snapshot()
        if not positions:
            raise RuntimeError("No holdings remain after sell orders")
        prices = {ticker: client.latest_price(ticker) for ticker in positions}
        reference_ticker = next(iter(positions))
        orderable_cash = client.orderable_cash(
            reference_ticker,
            prices[reference_ticker],
        )
        plan = build_order_plan(
            positions,
            target_weights,
            prices,
            client.open_orders(),
            orderable_cash,
            portfolio_equity=plan["invested_assets"],
        )
        if any(order["action"] == "SELL" for order in plan["orders"]):
            return submitted, "sell_rebalance_pending", plan

    for order in plan["orders"]:
        if not order["action"].startswith("BUY") or order["qty"] <= 0:
            continue
        client.submit_market_order(order["symbol"], "BUY", order["qty"])
        submitted.append(
            {"symbol": order["symbol"], "side": "BUY", "qty": order["qty"]}
        )

    return submitted, "submitted", plan


def lambda_handler(event, context):
    invocation_started_at = time.monotonic()
    _LOGGER.info("invocation status=start")
    try:
        if not isinstance(event, dict):
            raise ValueError("Lambda event must be an object")

        dry_run = _environment_flag("KIS_DRY_RUN", "true")
        enable_orders = _environment_flag("KIS_ENABLE_ORDERS", "false")
        if not dry_run and not enable_orders:
            raise RuntimeError(
                "Live orders disabled. Set KIS_ENABLE_ORDERS=true to enable."
            )

        with _log_stage("initialize_clients"):
            state_table = _get_state_table()
            client = KISClient(token_cache=DynamoDBTokenCache(state_table))

        with _log_stage("account_snapshot"):
            positions = client.account_snapshot()
        if not positions:
            raise RuntimeError("No current holdings; cannot derive starting weights")
        portfolio_id = _portfolio_id(client.account)
        with _log_stage("load_portfolio_state"):
            state_version, persisted_state = _load_portfolio_state(
                state_table,
                portfolio_id,
            )
            session_date = _session_date(event)
            expected_interval, new_session = _expected_interval_for_session(
                persisted_state,
                session_date,
            )
        if persisted_state is not None and persisted_state.get("execution_status") in {
            "submitting",
            "sell_fill_unconfirmed",
            "sell_rebalance_pending",
        }:
            raise RuntimeError(
                "Previous live order status is unresolved; reconcile KIS orders "
                "before processing another interval"
            )

        observation_event = event
        with _log_stage("fetch_and_validate_observations"):
            if (
                "realized_returns" not in event
                and "realized_variances" not in event
            ):
                observation_event = {
                    **event,
                    **build_realized_observations(
                        client,
                        positions,
                        expected_interval,
                        session_date,
                    ),
                }
            observations = _validate_observations(
                observation_event,
                positions,
                default_interval_index=expected_interval,
            )
            interval_index = observations["interval_index"]
            if interval_index != expected_interval:
                raise ValueError(
                    f"Expected interval_index {expected_interval} for session "
                    f"{session_date}, got {interval_index}"
                )
        _log_rebalance_event(
            "rebalance_observations",
            context,
            symbols=positions,
            session_date=session_date,
            interval_index=interval_index,
            source="event" if observation_event is event else "kis",
            tickers=sorted(positions),
            realized_returns=observations["realized_returns"],
            realized_variances=observations["realized_variances"],
            realized_daily_returns=observations.get("realized_daily_returns"),
        )

        with _log_stage("load_or_train_models"):
            models_path = Path(
                os.getenv(
                    "GARCH_MODEL_PATH",
                    str(Path(__file__).with_name("trained_models.json")),
                )
            )
            (
                load_trained_models,
                save_trained_models,
                PortfolioRiskAllocator,
                PortfolioRiskConfig,
            ) = _load_garch_runtime()
            cache_path = os.getenv(
                "GARCH_MODEL_CACHE_PATH",
                str(Path(tempfile.gettempdir()) / "trained_models.json"),
            )
            models = load_or_train_models_for_holdings(
                positions,
                models_path,
                cache_path,
                model_loader=load_trained_models,
                training_runtime_loader=_load_garch_training_runtime,
                yahoo_suffix=os.getenv("YAHOO_TICKER_SUFFIX", ".KS"),
            )
        with _log_stage("restore_persisted_models"):
            if persisted_state is not None:
                persisted_models = _deserialize_models(
                    persisted_state["models_json"],
                    load_trained_models,
                )
                models.update(persisted_models)

        with _log_stage("calculate_allocation"):
            market_values = {
                ticker: _number(
                    position.get("market_value", 0),
                    f"{ticker}.market_value",
                )
                for ticker, position in positions.items()
            }
            if any(value < 0 for value in market_values.values()):
                raise RuntimeError("Negative holding value; aborting")
            invested_assets = sum(market_values.values())
            if invested_assets <= 0:
                raise RuntimeError("No invested assets to allocate")

            current_weights = {
                ticker: market_values[ticker] / invested_assets
                for ticker in positions
            }

            allocator = PortfolioRiskAllocator(
                models,
                current_weights,
                PortfolioRiskConfig(rebalance_band=REBALANCE_THRESHOLD),
            )
            allocator.ewma_risk.update(
                persisted_state.get("ewma_risk", {})
                if persisted_state is not None
                else {}
            )
            forecasts = (
                persisted_state["next_interval_forecasts"]
                if persisted_state is not None and not new_session
                else allocator.start_interval(interval_index)
            )
            forecasts = {
                ticker: forecasts[ticker]
                if ticker in forecasts
                else models[ticker].forecast_interval(interval_index)
                for ticker in positions
            }
            allocation = allocator.finish_interval(
                prior_forecasts=forecasts,
                realized_returns=observations["realized_returns"],
                realized_variances=observations["realized_variances"],
                completed_interval_index=observations["interval_index"],
                realized_daily_returns=observations.get("realized_daily_returns"),
            )
            target_weights = allocator.apply_rebalance_band(
                current_weights,
                allocation["target_weights"],
            )
            target_weights = {
                ticker: float(weight) for ticker, weight in target_weights.items()
            }
        _log_rebalance_event(
            "rebalance_allocation",
            context,
            symbols=positions,
            session_date=session_date,
            interval_index=interval_index,
            current_weights=current_weights,
            forecasts=forecasts,
            risk_signals=allocation["risk_signals"],
            raw_target_weights=allocation["target_weights"],
            target_weights_after_rebalance_band=target_weights,
            rebalance_band=REBALANCE_THRESHOLD,
            ewma_risk=allocator.ewma_risk,
        )

        with _log_stage("fetch_quotes_and_build_order_plan"):
            prices = {
                ticker: client.latest_price(ticker) for ticker in positions
            }
            reference_ticker = next(iter(positions))
            orderable_cash = client.orderable_cash(
                reference_ticker,
                prices[reference_ticker],
            )
            plan = build_order_plan(
                positions,
                target_weights,
                prices,
                client.open_orders(),
                orderable_cash,
            )
        actionable_orders = [
            order
            for order in plan["orders"]
            if order["qty"] > 0
            and (order["action"] == "SELL" or order["action"].startswith("BUY"))
        ]
        order_decision = (
            "dry_run_only"
            if dry_run
            else "submit_orders"
            if actionable_orders
            else "no_orders_required"
        )
        _log_rebalance_event(
            "rebalance_order_plan",
            context,
            symbols=positions,
            session_date=session_date,
            interval_index=interval_index,
            decision=order_decision,
            dry_run=dry_run,
            orders_enabled=enable_orders,
            invested_assets=plan["invested_assets"],
            orderable_cash=plan["orderable_cash"],
            buy_budget=plan["buy_budget"],
            prices=prices,
            orders=plan["orders"],
        )
        next_interval_index = (interval_index + 1) % _INTERVAL_COUNT
        with _log_stage("serialize_next_state"):
            next_state = {
                "session_date": session_date,
                "expected_interval_index": next_interval_index,
                "session_complete": interval_index == _INTERVAL_COUNT - 1,
                "models_json": _serialize_models(models, save_trained_models),
                "next_interval_forecasts": allocation["next_interval_forecasts"],
                "ewma_risk": allocator.ewma_risk,
                "execution_status": "submitting" if not dry_run else "dry_run",
            }

        submitted_orders = []
        order_status = "dry_run"
        with _log_stage("persist_state_and_submit_orders"):
            if dry_run:
                _save_portfolio_state(
                    state_table,
                    portfolio_id,
                    state_version,
                    next_state,
                )
            else:
                pending_state = {
                    **next_state,
                    "expected_interval_index": interval_index,
                    "session_complete": False,
                    "pending_expected_interval_index": next_interval_index,
                }
                _save_portfolio_state(
                    state_table,
                    portfolio_id,
                    state_version,
                    pending_state,
                )
                submitted_orders, order_status, plan = _submit_rebalance_orders(
                    client,
                    positions,
                    target_weights,
                    plan,
                )
                if order_status == "submitted":
                    next_state["execution_status"] = order_status
                    next_state["submitted_orders"] = submitted_orders
                else:
                    next_state = {
                        **pending_state,
                        "execution_status": order_status,
                        "submitted_orders": submitted_orders,
                    }
                _save_portfolio_state(
                    state_table,
                    portfolio_id,
                    state_version + 1,
                    next_state,
                )

        result = {
            "dry_run": dry_run,
            "model_state_persisted": True,
            "interval_index": interval_index,
            "order_status": order_status,
            "invested_assets": plan["invested_assets"],
            "orderable_cash": plan["orderable_cash"],
            "buy_budget": plan["buy_budget"],
            "current_weights": current_weights,
            "target_weights": target_weights,
            "orders": plan["orders"],
            "submitted_orders": submitted_orders,
            "risk_signals": allocation["risk_signals"],
        }
        _log_rebalance_event(
            "rebalance_execution",
            context,
            symbols=positions,
            session_date=session_date,
            interval_index=interval_index,
            dry_run=dry_run,
            order_status=order_status,
            submitted_orders=submitted_orders,
            next_interval_index=next_interval_index,
            session_complete=next_state["session_complete"],
        )
        return result
    finally:
        _LOGGER.info(
            "invocation status=exit duration_ms=%.0f",
            (time.monotonic() - invocation_started_at) * 1000,
        )
