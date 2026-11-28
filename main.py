
import os
import re
import math
import logging
import asyncio
import json
import threading

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
from datetime import datetime, timezone, timedelta

import requests

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO,
)

TOKEN = os.getenv("BOT_TOKEN")
WEBAPP_URL = os.getenv("WEBAPP_URL")
API = "https://biquote.io/api"
OTCHARTS_API = "https://otcharts.com/v1"
OTCHARTS_API_KEY = os.getenv("OTCHARTS_API_KEY")
OTC_CACHE_TTL = 60
_otc_cache = {}
_otc_cache_lock = threading.Lock()
BINANCE_API = "https://data-api.binance.vision/api/v3"
CRYPTO_CACHE_TTL = 30
_crypto_cache = {}
_crypto_cache_lock = threading.Lock()
INDEX_COMPONENTS = {
    "TOTAL": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"],
    "TOTAL2": ["ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"],
    "OTHERS": ["BNBUSDT", "SOLUSDT", "XRPUSDT"],
    "BTC.D": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"],
    "OTHERS.D": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"],
}

MARKETS = {
    "forex": "Forex",
    "otc": "OTC",
    "crypto": "Криптовалюты",
    "crypto_idx": "Crypto IDX",
    "altcoin_idx": "Altcoin IDX",
}

ASSETS = {
    "forex": [
        "EUR/USD", "GBP/USD", "USD/JPY",
        "AUD/USD", "USD/CAD", "EUR/JPY",
    ],
    "otc": [
        "EUR/USD OTC", "GBP/USD OTC",
        "USD/JPY OTC", "AUD/USD OTC", "EUR/JPY OTC",
    ],
    "crypto": [
        "BTC/USDT", "ETH/USDT", "BNB/USDT",
        "SOL/USDT", "XRP/USDT",
    ],
    "crypto_idx": ["TOTAL", "TOTAL2", "BTC.D"],
    "altcoin_idx": ["OTHERS", "OTHERS.D"],
}

TIMEFRAMES = {
    "M1": "1m",
    "M5": "5m",
    "M15": "15m",
}

EXPIRIES = [
    "1 минута",
    "2 минуты",
    "3 минуты",
    "5 минут",
]


def keyboard(items, prefix, columns=2):
    buttons = [
        InlineKeyboardButton(name, callback_data=f"{prefix}:{key}")
        for key, name in items
    ]
    rows = [
        buttons[index:index + columns]
        for index in range(0, len(buttons), columns)
    ]
    return InlineKeyboardMarkup(rows)


def timeframe_keyboard():
    return keyboard(
        [(key, key) for key in TIMEFRAMES],
        "time",
    )


def main_menu_keyboard():
    market_buttons = [
        InlineKeyboardButton(name, callback_data=f"market:{key}")
        for key, name in MARKETS.items()
    ]
    buttons = [
        market_buttons[index:index + 2]
        for index in range(0, len(market_buttons), 2)
    ]
    return InlineKeyboardMarkup(buttons)


def mini_app_keyboard():
    if not WEBAPP_URL or not WEBAPP_URL.startswith("https://"):
        return None
    return ReplyKeyboardMarkup(
        [[KeyboardButton(
            "Открыть DANTEZ Mini App",
            web_app=WebAppInfo(url=WEBAPP_URL),
        )]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Открыть торговый терминал",
    )


def action_keyboard():
    return keyboard(
        [
            ("analyze", "Провести анализ"),
            ("back", "Выбрать другой актив"),
        ],
        "action",
    )


def ema_series(values, period):
    result = [None] * len(values)

    if len(values) < period:
        return result

    current = sum(values[:period]) / period
    result[period - 1] = current

    multiplier = 2 / (period + 1)

    for i in range(period, len(values)):
        current = (
            values[i] * multiplier
            + current * (1 - multiplier)
        )
        result[i] = current

    return result


def calculate_rsi(values, period=14):
    if len(values) <= period:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(change, 0) for change in changes]
    losses = [max(-change, 0) for change in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def get_market_data(asset, timeframe):
    if timeframe not in TIMEFRAMES:
        raise ValueError("Неизвестный таймфрейм.")

    symbol = asset.replace("/", "").upper()

    if not re.fullmatch(r"[A-Z]{6}", symbol):
        raise ValueError("Некорректное название валютной пары.")

    interval = TIMEFRAMES[timeframe]
    headers = {
        "User-Agent": "DANTEZ-SIGNALS/1.0",
    }

    quote_response = requests.get(
        f"{API}/{symbol}",
        headers=headers,
        timeout=12,
    )
    quote_response.raise_for_status()

    quote = quote_response.json()

    if not isinstance(quote, dict):
        raise ValueError("Неверный формат котировки.")

    if quote.get("stale") is True:
        raise ValueError("Котировка устарела.")

    if quote.get("exchange") != "FOREX":
        raise ValueError(
            "API не подтвердил, что этот актив относится к Forex."
        )

    if quote.get("marketState") != "open":
        raise ValueError(
            "Рынок закрыт или данные сейчас недоступны."
        )

    quote_age = quote.get("quoteAgeSeconds")

    if quote_age is None:
        raise ValueError(
            "API не предоставил возраст котировки."
        )

    try:
        quote_age = float(quote_age)
    except (TypeError, ValueError):
        raise ValueError("Некорректное время котировки.")

    if not math.isfinite(quote_age) or quote_age > 180 or quote_age < 0:
        raise ValueError("Последняя котировка слишком старая.")

    response = requests.get(
        f"{API}/{symbol}/ohlc",
        params={
            "interval": interval,
            "limit": 300,
        },
        headers=headers,
        timeout=15,
    )
    response.raise_for_status()

    data = response.json()

    if not isinstance(data, dict):
        raise ValueError("Неверный формат исторических данных.")

    bars = data.get("bars", [])

    if not isinstance(bars, list):
        raise ValueError("Неверный формат свечей.")

    completed = []

    for bar in bars:
        if not isinstance(bar, dict):
            continue

        # Используем только полностью закрытые свечи.
        if bar.get("isOpen") is not False:
            continue

        try:
            close = float(bar["close"])

            if not math.isfinite(close) or close <= 0:
                continue

            open_time = datetime.fromisoformat(
                bar["openTime"].replace("Z", "+00:00")
            )

            if open_time.tzinfo is None:
                continue

            completed.append({
                "close": close,
                "openTime": open_time,
            })

        except (KeyError, TypeError, ValueError, AttributeError):
            continue

    completed.sort(key=lambda item: item["openTime"])

    if len(completed) < 60:
        raise ValueError(
            "Недостаточно закрытых свечей для анализа."
        )

    minutes = int(timeframe[1:])
    last_bar = completed[-1]

    candle_close_time = (
        last_bar["openTime"]
        + timedelta(minutes=minutes)
    )

    age = (
        datetime.now(timezone.utc) - candle_close_time
    ).total_seconds()

    if age < -60 or age > minutes * 60 * 3:
        raise ValueError(
            "Свечи устарели. Анализ отменён."
        )

    closes = [
        item["close"]
        for item in completed
    ]

    return closes, last_bar


def get_otc_market_data(asset, timeframe):
    """Fetch Pocket Option OTC candles from OTCharts (read-only)."""
    if not OTCHARTS_API_KEY:
        raise ValueError(
            "OTC источник не настроен: добавь OTCHARTS_API_KEY в переменные хостинга."
        )
    if timeframe not in TIMEFRAMES:
        raise ValueError("Неизвестный таймфрейм.")

    symbol = asset.upper().replace(" OTC", "").replace("/", "").replace(" ", "") + "_otc"
    allowed_symbols = {
        item.upper().replace(" OTC", "").replace("/", "").replace(" ", "") + "_otc"
        for item in ASSETS["otc"]
    }
    if symbol not in allowed_symbols:
        raise ValueError("Этот OTC-инструмент не разрешён в настройках бота.")

    tf_seconds = {"M1": 60, "M5": 300, "M15": 900}[timeframe]
    cache_key = (symbol, tf_seconds)
    now = datetime.now(timezone.utc)

    with _otc_cache_lock:
        cached = _otc_cache.get(cache_key)
        if cached and (now - cached["saved_at"]).total_seconds() < OTC_CACHE_TTL:
            return cached["closes"], cached["last_bar"]

    headers = {
        "Authorization": f"Bearer {OTCHARTS_API_KEY}",
        "User-Agent": "DANTEZ-SIGNALS/1.0",
        "Accept": "application/json",
    }
    response = requests.get(
        f"{OTCHARTS_API}/candles",
        params={
            "venue": "otc",
            "symbol": symbol,
            "tf": tf_seconds,
            "limit": 120,
        },
        headers=headers,
        timeout=15,
    )

    if response.status_code in (401, 402, 403, 429):
        messages = {
            401: "OTCharts отклонил ключ. Проверь OTCHARTS_API_KEY.",
            402: "OTCharts не разрешил запрос для текущего тарифа.",
            403: "Тариф OTCharts не открывает Pocket Option OTC или этот инструмент.",
            429: "Лимит запросов OTCharts исчерпан. Повтори позже.",
        }
        raise ValueError(messages[response.status_code])

    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("OTCharts вернул данные неизвестного формата.")

    if payload.get("open") is False:
        raise ValueError("Этот инструмент Pocket Option сейчас закрыт для торговли.")

    candles = payload.get("candles")
    if not isinstance(candles, list):
        raise ValueError("В ответе OTCharts отсутствует список свечей.")

    gaps = payload.get("gaps") or {}
    if isinstance(gaps, dict) and int(gaps.get("missingBars") or 0) > 0:
        raise ValueError("В OTC-истории обнаружены пропуски свечей. Анализ отменён.")

    completed = []
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        try:
            timestamp = int(candle["time"])
            # Pocket Option timestamps in OTCharts are UTC+2.
            open_time = datetime.fromtimestamp(timestamp - 7200, tz=timezone.utc)
            open_price = float(candle["open"])
            high = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])
            values = (open_price, high, low, close)

            if not all(math.isfinite(value) and value > 0 for value in values):
                continue
            if low > min(open_price, close) or high < max(open_price, close) or low > high:
                continue
            # Exclude a candle that has not closed yet.
            if open_time + timedelta(seconds=tf_seconds) > now:
                continue

            completed.append({"close": close, "openTime": open_time})
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue

    completed.sort(key=lambda item: item["openTime"])
    if len(completed) < 60:
        raise ValueError(
            "OTCharts вернул меньше 60 закрытых свечей. Для анализа данных недостаточно."
        )

    last_bar = completed[-1]
    candle_close_time = last_bar["openTime"] + timedelta(seconds=tf_seconds)
    age = (now - candle_close_time).total_seconds()
    if age < 0 or age > tf_seconds * 3:
        raise ValueError("Последние OTC-свечи устарели. Анализ отменён.")

    closes = [item["close"] for item in completed]
    with _otc_cache_lock:
        _otc_cache[cache_key] = {
            "closes": closes,
            "last_bar": last_bar,
            "saved_at": now,
        }

    return closes, last_bar


def get_binance_candles(symbol, timeframe):
    """Read public Binance Spot klines; no API key or trading permission is used."""
    if timeframe not in TIMEFRAMES:
        raise ValueError("Неизвестный таймфрейм.")

    cache_key = (symbol, timeframe)
    now = datetime.now(timezone.utc)
    with _crypto_cache_lock:
        cached = _crypto_cache.get(cache_key)
        if cached and (now - cached["saved_at"]).total_seconds() < CRYPTO_CACHE_TTL:
            return cached["candles"]

    response = requests.get(
        f"{BINANCE_API}/klines",
        params={
            "symbol": symbol,
            "interval": TIMEFRAMES[timeframe],
            "limit": 150,
        },
        headers={"User-Agent": "DANTEZ-SIGNALS/1.0"},
        timeout=15,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise ValueError("Binance вернул неверный формат свечей.")

    now_ms = int(now.timestamp() * 1000)
    tf_seconds = {"M1": 60, "M5": 300, "M15": 900}[timeframe]
    candles = []

    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        try:
            open_ms = int(row[0])
            close_ms = int(row[6])
            values = [float(row[i]) for i in (1, 2, 3, 4)]
            open_price, high, low, close = values

            if close_ms >= now_ms:
                continue
            if not all(math.isfinite(value) and value > 0 for value in values):
                continue
            if low > min(open_price, close) or high < max(open_price, close) or low > high:
                continue

            candles.append({
                "time": open_ms,
                "close_time": close_ms,
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
            })
        except (TypeError, ValueError, OverflowError):
            continue

    candles.sort(key=lambda candle: candle["time"])
    if len(candles) < 60:
        raise ValueError(
            f"Binance вернул недостаточно закрытых свечей для {symbol}."
        )

    last = candles[-1]
    age = (now_ms - last["close_time"]) / 1000
    if age < 0 or age > tf_seconds * 3:
        raise ValueError(f"Данные Binance для {symbol} устарели.")

    with _crypto_cache_lock:
        _crypto_cache[cache_key] = {
            "candles": candles,
            "saved_at": now,
        }
    return candles


def get_crypto_market_data(asset, timeframe):
    symbol = asset.replace("/", "").upper()
    allowed = {item.replace("/", "") for item in ASSETS["crypto"]}
    if symbol not in allowed:
        raise ValueError("Эта криптовалютная пара не разрешена.")
    candles = get_binance_candles(symbol, timeframe)
    return (
        [candle["close"] for candle in candles],
        {"openTime": datetime.fromtimestamp(candles[-1]["time"] / 1000, tz=timezone.utc)},
    )


def get_crypto_index_data(asset, timeframe):
    """Build transparent equal-weighted index proxies from Binance Spot candles.

    These are not official TradingView TOTAL/TOTAL2/BTC.D/OTHERS indices.
    Every constituent is normalized to 100 at the first shared candle.
    """
    if asset not in INDEX_COMPONENTS:
        raise ValueError("Неизвестный расчётный индекс.")

    symbols = INDEX_COMPONENTS[asset]
    series = {symbol: get_binance_candles(symbol, timeframe) for symbol in symbols}

    common_times = set(candle["time"] for candle in series[symbols[0]])
    for symbol in symbols[1:]:
        common_times.intersection_update(
            candle["time"] for candle in series[symbol]
        )
    times = sorted(common_times)

    if len(times) < 60:
        raise ValueError("Недостаточно синхронных свечей для расчётного индекса.")

    by_symbol = {
        symbol: {candle["time"]: candle for candle in series[symbol]}
        for symbol in symbols
    }
    first_time = times[0]
    baselines = {
        symbol: by_symbol[symbol][first_time]["close"]
        for symbol in symbols
    }

    def normalized(symbol, timestamp):
        candle = by_symbol[symbol][timestamp]
        base = baselines[symbol]
        return {
            key: candle[key] / base * 100
            for key in ("open", "high", "low", "close")
        }

    btc_symbol = "BTCUSDT"
    alt_symbols = [symbol for symbol in symbols if symbol != btc_symbol]
    result = []

    for timestamp in times:
        parts = {
            symbol: normalized(symbol, timestamp)
            for symbol in symbols
        }

        if asset in ("BTC.D", "OTHERS.D"):
            btc = parts[btc_symbol]
            alt = {
                key: sum(parts[symbol][key] for symbol in alt_symbols)
                for key in ("open", "high", "low", "close")
            }

            if asset == "BTC.D":
                open_value = btc["open"] / (btc["open"] + alt["open"]) * 100
                close_value = btc["close"] / (btc["close"] + alt["close"]) * 100
                high_value = btc["high"] / (btc["high"] + alt["low"]) * 100
                low_value = btc["low"] / (btc["low"] + alt["high"]) * 100
            else:
                open_value = alt["open"] / (btc["open"] + alt["open"]) * 100
                close_value = alt["close"] / (btc["close"] + alt["close"]) * 100
                high_value = alt["high"] / (btc["low"] + alt["high"]) * 100
                low_value = alt["low"] / (btc["high"] + alt["low"]) * 100
        else:
            selected = [parts[symbol] for symbol in symbols]
            count = len(selected)
            open_value = sum(item["open"] for item in selected) / count
            close_value = sum(item["close"] for item in selected) / count
            high_value = sum(item["high"] for item in selected) / count
            low_value = sum(item["low"] for item in selected) / count

        values = (open_value, high_value, low_value, close_value)
        if not all(math.isfinite(value) and value > 0 for value in values):
            continue
        if low_value > min(open_value, close_value) or high_value < max(open_value, close_value):
            continue

        result.append({
            "time": timestamp,
            "open": open_value,
            "high": high_value,
            "low": low_value,
            "close": close_value,
        })

    if len(result) < 60:
        raise ValueError("Не удалось построить достаточно расчётных свечей индекса.")

    tf_seconds = {"M1": 60, "M5": 300, "M15": 900}[timeframe]
    last = result[-1]
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    age = (now_ms - (last["time"] + tf_seconds * 1000)) / 1000
    if age < 0 or age > tf_seconds * 3:
        raise ValueError("Последние свечи расчётного индекса устарели.")

    return (
        [candle["close"] for candle in result],
        {"openTime": datetime.fromtimestamp(last["time"] / 1000, tz=timezone.utc)},
    )


def analyze_market(asset, timeframe, expiry, market="forex"):
    if market == "otc":
        closes, last_bar = get_otc_market_data(asset, timeframe)
    elif market == "forex":
        closes, last_bar = get_market_data(asset, timeframe)
    elif market == "crypto":
        closes, last_bar = get_crypto_market_data(asset, timeframe)
    elif market in ("crypto_idx", "altcoin_idx"):
        closes, last_bar = get_crypto_index_data(asset, timeframe)
    else:
        raise ValueError("Источник данных для выбранного рынка не подключён.")

    ema9 = ema_series(closes, 9)
    ema21 = ema_series(closes, 21)

    rsi = calculate_rsi(closes, 14)

    fast = ema_series(closes, 12)
    slow = ema_series(closes, 26)

    macd_values = [
        fast[i] - slow[i]
        for i in range(len(closes))
        if fast[i] is not None and slow[i] is not None
    ]

    signal_values = ema_series(macd_values, 9)

    if not signal_values or signal_values[-1] is None:
        raise ValueError(
            "Недостаточно данных для расчёта MACD."
        )

    macd = macd_values[-1]
    macd_signal = signal_values[-1]
    histogram = macd - macd_signal

    e9 = ema9[-1]
    e21 = ema21[-1]

    if rsi is None or e9 is None or e21 is None:
        raise ValueError(
            "Не удалось рассчитать индикаторы."
        )

    up = (
        e9 > e21
        and 52 < rsi < 68
        and macd > macd_signal
        and histogram > 0
    )

    down = (
        e9 < e21
        and 32 < rsi < 48
        and macd < macd_signal
        and histogram < 0
    )

    if up:
        direction = "UP ↑"
        explanation = (
            "Индикаторы показывают согласованность в пользу роста."
        )
    elif down:
        direction = "DOWN ↓"
        explanation = (
            "Индикаторы показывают согласованность в пользу снижения."
        )
    else:
        direction = "NO TRADE"
        explanation = (
            "Нет достаточного согласованного подтверждения."
        )

    return (
        direction,
        explanation,
        e9,
        e21,
        rsi,
        macd,
        macd_signal,
        last_bar["openTime"],
        expiry,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.message.reply_text(
        "◆ DANTEZ SIGNALS ◆\n"
        "PREMIUM MARKET TERMINAL\n\n"
        "Выбери торговый рынок:",
        reply_markup=main_menu_keyboard(),
    )

    app_keyboard = mini_app_keyboard()
    if app_keyboard:
        await update.message.reply_text(
            "Для передачи параметров анализа открой Mini App кнопкой ниже. "
            "Она использует поддерживаемый Telegram способ отправки данных боту.",
            reply_markup=app_keyboard,
        )
    else:
        await update.message.reply_text(
            "Адрес Mini App не настроен. Проверь переменную WEBAPP_URL."
        )


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app_keyboard = mini_app_keyboard()
    if not app_keyboard:
        await update.message.reply_text(
            "Адрес Mini App не настроен. Проверь переменную WEBAPP_URL."
        )
        return
    await update.message.reply_text(
        "Открой DANTEZ Mini App кнопкой ниже:",
        reply_markup=app_keyboard,
    )


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        action, value = query.data.split(":", 1)

        if action == "market":
            if value not in MARKETS:
                raise ValueError("Неизвестный рынок.")

            context.user_data["market_key"] = value
            context.user_data["market"] = MARKETS[value]

            assets = ASSETS.get(value, [])

            items = [
                (str(i), asset)
                for i, asset in enumerate(assets)
            ]

            items.append(("custom", "Ввести свой актив"))

            await query.edit_message_text(
                "◆ DANTEZ SIGNALS ◆\n"
                f"РЫНОК: {MARKETS[value].upper()}\n\n"
                "Выбери инструмент для анализа:",
                reply_markup=keyboard(items, "asset"),
            )

        elif action == "asset":
            market_key = context.user_data.get("market_key")

            if market_key not in MARKETS:
                raise ValueError("Сначала выбери рынок через /start.")

            if value == "custom":
                context.user_data["awaiting_asset"] = True

                await query.edit_message_text(
                    "◆ РУЧНОЙ ВЫБОР АКТИВА ◆\n\n"
                    "Введи торговую пару в формате EUR/USD.\n"
                    "Например: EUR/USD или GBP/JPY.\n\n"
                    "Пока источник котировок подключён только для Forex."
                )
                return

            assets = ASSETS.get(market_key, [])

            if not value.isdigit() or int(value) >= len(assets):
                raise ValueError("Неизвестный актив.")

            context.user_data["asset"] = assets[int(value)]

            await query.edit_message_text(
                f"Актив: {context.user_data['asset']}\n\n"
                "Выбери таймфрейм:",
                reply_markup=timeframe_keyboard(),
            )

        elif action == "time":
            if value not in TIMEFRAMES:
                raise ValueError("Неизвестный таймфрейм.")

            context.user_data["timeframe"] = value

            await query.edit_message_text(
                "Выбери срок экспирации:",
                reply_markup=keyboard(
                    [(item, item) for item in EXPIRIES],
                    "expiry",
                ),
            )

        elif action == "expiry":
            if value not in EXPIRIES:
                raise ValueError("Неизвестная экспирация.")

            context.user_data["expiry"] = value

            await query.edit_message_text(
                "◆ ПАРАМЕТРЫ АНАЛИЗА ◆\n\n"
                f"Рынок: {context.user_data.get('market')}\n"
                f"Актив: {context.user_data.get('asset')}\n"
                f"Таймфрейм: {context.user_data.get('timeframe')}\n"
                f"Экспирация: {value}\n\n"
                "Нажми кнопку для анализа.",
                reply_markup=action_keyboard(),
            )

        elif action == "action":
            if value == "back":
                await query.edit_message_text(
                    "Выбери рынок:",
                    reply_markup=main_menu_keyboard(),
                )
                return

            if value == "analyze":
                await run_analysis(query, context)

    except ValueError as error:
        await query.message.reply_text(str(error))


async def webapp_data(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Receive validated selections sent by the Telegram Mini App."""
    message = update.effective_message
    user_data = message.web_app_data

    try:
        payload = json.loads(user_data.data)
    except (TypeError, json.JSONDecodeError):
        await message.reply_text("Не удалось прочитать настройки Mini App. Открой /start и попробуй снова.")
        return

    if not isinstance(payload, dict) or payload.get("version") != 1:
        await message.reply_text("Неверный формат настроек Mini App.")
        return

    market = payload.get("market")
    asset = payload.get("asset")
    timeframe = payload.get("timeframe")
    expiry = payload.get("expiry")

    allowed_assets = {
        "forex": ASSETS["forex"],
        "otc": ASSETS["otc"],
        "crypto": ASSETS["crypto"],
        "crypto_idx": ["TOTAL", "TOTAL2", "BTC.D"],
        "altcoin_idx": ["OTHERS", "OTHERS.D"],
    }

    if market not in MARKETS:
        await message.reply_text("Неизвестный рынок. Открой /start и выбери рынок заново.")
        return
    if not isinstance(asset, str) or asset not in allowed_assets.get(market, []):
        await message.reply_text("Этот актив не входит в список доступных инструментов.")
        return
    if timeframe not in TIMEFRAMES or expiry not in EXPIRIES:
        await message.reply_text("Неверный таймфрейм или экспирация.")
        return

    context.user_data.clear()
    context.user_data.update({
        "market_key": market,
        "market": MARKETS[market],
        "asset": asset,
        "timeframe": timeframe,
        "expiry": expiry,
    })

    await message.reply_text(
        "◆ DANTEZ SIGNALS ◆\n"
        "ПАРАМЕТРЫ ПРИНЯТЫ — ЗАПУСКАЮ АНАЛИЗ\n\n"
        f"Рынок: {MARKETS[market]}\n"
        f"Актив: {asset}\n"
        f"Таймфрейм: {timeframe}\n"
        f"Экспирация: {expiry}\n\n"
        "График Mini App не блокирует анализ. Запрашиваю рыночные данные..."
    )

    # Запускаем анализ сразу после нажатия кнопки в Mini App.
    # Пользователю больше не нужно нажимать вторую кнопку в чате.
    await run_analysis(message, context)


async def custom_asset(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not context.user_data.get("awaiting_asset"):
        return

    asset = update.message.text.strip().upper()

    if not re.fullmatch(r"[A-Z]{3}/?[A-Z]{3}", asset):
        await update.message.reply_text(
            "Неверный формат. Пример: EUR/USD."
        )
        return

    if "/" not in asset:
        asset = asset[:3] + "/" + asset[3:]

    context.user_data["asset"] = asset
    context.user_data["awaiting_asset"] = False

    await update.message.reply_text(
        f"Выбран актив: {asset}\n\n"
        "Выбери таймфрейм:",
        reply_markup=timeframe_keyboard(),
    )


async def run_analysis(source, context):
    reply_target = source.message if hasattr(source, "message") else source
    market = context.user_data.get("market_key")

    if market not in ("forex", "otc", "crypto", "crypto_idx", "altcoin_idx"):
        await reply_target.reply_text(
            "Источник котировок для этого рынка пока не подключён.\n"
            "Анализ отменён, чтобы не выдавать ложные сигналы."
        )
        return

    asset = context.user_data.get("asset")
    timeframe = context.user_data.get("timeframe")
    expiry = context.user_data.get("expiry")

    if not all([asset, timeframe, expiry]):
        await reply_target.reply_text(
            "Сначала выбери актив, таймфрейм и экспирацию через /start."
        )
        return

    await reply_target.reply_text(
        "Получаю котировки и анализирую закрытые свечи..."
    )

    try:
        result = await asyncio.to_thread(
            analyze_market,
            asset,
            timeframe,
            expiry,
            market,
        )

        (
            direction,
            explanation,
            e9,
            e21,
            rsi,
            macd,
            macd_signal,
            candle_time,
            selected_expiry,
        ) = result

        candle_text = candle_time.strftime("%H:%M UTC")
        market_labels = {
            "forex": "FOREX / BIQUOTE",
            "otc": "POCKET OPTION OTC / OTCHARTS",
            "crypto": "CRYPTO / BINANCE SPOT",
            "crypto_idx": "CRYPTO IDX / CALCULATED BASKET",
            "altcoin_idx": "ALTCOIN IDX / CALCULATED BASKET",
        }
        market_label = market_labels.get(market, market.upper())

        message = (
            "◆ DANTEZ SIGNALS ◆\n"
            "PREMIUM MARKET ANALYSIS\n\n"
            f"АКТИВ  |  {asset}\n"
            f"РЫНОК  |  {market_label}\n"
            f"ТАЙМФРЕЙМ  |  {timeframe}\n\n"
            f"СИГНАЛ  |  {direction}\n"
            f"{explanation}\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "ТЕХНИЧЕСКИЕ ИНДИКАТОРЫ\n"
            f"EMA 9: {e9:.6f}\n"
            f"EMA 21: {e21:.6f}\n"
            f"RSI 14: {rsi:.2f}\n"
            f"MACD: {macd:.7f}\n"
            f"MACD Signal: {macd_signal:.7f}\n\n"
            f"Последняя закрытая свеча: {candle_text}\n"
            f"ЭКСПИРАЦИЯ  |  {selected_expiry}\n\n"
            "Экспирация выбрана тобой, а не рассчитана "
            "как гарантированно подходящая.\n"
            + ("Индекс рассчитан как равновзвешенная нормализованная корзина Binance Spot; "
               "BTC.D и OTHERS.D здесь являются относительными прокси, "
               "а не глобальной рыночной доминацией.\n"
               if market in ("crypto_idx", "altcoin_idx") else "")
            + "Источник: Binance Spot public market data. Только аналитика; результат не гарантирован."
        )

        await reply_target.reply_text(message)

    except requests.RequestException:
        logging.exception("Market API error")

        await reply_target.reply_text(
            "Не удалось получить данные рынка. Попробуй позже."
        )

    except (ValueError, KeyError, TypeError):
        logging.exception("Analysis error")

        await reply_target.reply_text(
            "Анализ отменён: данные устарели, неполные "
            "или имеют неверный формат."
        )

    except Exception:
        logging.exception("Unexpected error")

        await reply_target.reply_text(
            "Произошла внутренняя ошибка анализа."
        )


async def analyze_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not context.user_data.get("asset"):
        await update.message.reply_text(
            "Сначала настрой актив через /start."
        )
        return

    await run_analysis(update, context)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.message.reply_text(
        "Настройки сброшены. Отправь /start."
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "/start — выбор рынка и актива\n"
        "/analyze — провести анализ\n"
        "/stop — сбросить настройки\n"
        "/help — помощь"
    )



# ---------------- DANTEZ SIGNALS LIVE CHART API ----------------

CHART_ALLOWED_ORIGINS = [
    "https://dantezvipdantez-coder.github.io",
]
CHART_TIMEFRAME_SECONDS = {"M1": 60, "M5": 300, "M15": 900}

api_app = FastAPI(title="DANTEZ SIGNALS Market Data API", version="1.0.0")
api_app.add_middleware(
    CORSMiddleware,
    allow_origins=CHART_ALLOWED_ORIGINS,
    allow_methods=["GET"],
    allow_headers=["*"],
)


def get_chart_forex_candles(asset, timeframe):
    symbol = asset.replace("/", "").upper()
    if symbol not in {item.replace("/", "") for item in ASSETS["forex"]}:
        raise ValueError("Forex-инструмент не разрешён.")
    interval = TIMEFRAMES[timeframe]
    headers = {"User-Agent": "DANTEZ-SIGNALS/1.0"}
    quote_response = requests.get(f"{API}/{symbol}", headers=headers, timeout=12)
    quote_response.raise_for_status()
    quote = quote_response.json()
    if not isinstance(quote, dict) or quote.get("exchange") != "FOREX":
        raise ValueError("Источник не подтвердил Forex-котировку.")
    if quote.get("marketState") != "open" or quote.get("stale") is True:
        raise ValueError("Forex-рынок закрыт или котировка устарела.")
    age = float(quote.get("quoteAgeSeconds", 999999))
    if not math.isfinite(age) or age < 0 or age > 180:
        raise ValueError("Forex-котировка слишком старая.")
    response = requests.get(
        f"{API}/{symbol}/ohlc",
        params={"interval": interval, "limit": 180},
        headers=headers,
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    bars = payload.get("bars", []) if isinstance(payload, dict) else []
    result = []
    now = datetime.now(timezone.utc)
    seconds = CHART_TIMEFRAME_SECONDS[timeframe]
    for bar in bars:
        if not isinstance(bar, dict) or bar.get("isOpen") is not False:
            continue
        try:
            stamp = datetime.fromisoformat(bar["openTime"].replace("Z", "+00:00"))
            values = [float(bar[k]) for k in ("open", "high", "low", "close")]
            o, h, l, c = values
            if stamp.tzinfo is None or not all(math.isfinite(v) and v > 0 for v in values):
                continue
            if l > min(o, c) or h < max(o, c) or l > h:
                continue
            result.append({"time": int(stamp.timestamp()), "open": o, "high": h, "low": l, "close": c})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    result.sort(key=lambda x: x["time"])
    if len(result) < 30:
        raise ValueError("Недостаточно закрытых Forex-свечей.")
    age = now.timestamp() - (result[-1]["time"] + seconds)
    if age < -60 or age > seconds * 3:
        raise ValueError("Forex-свечи устарели.")
    return result


def get_chart_otc_candles(asset, timeframe):
    if not OTCHARTS_API_KEY:
        raise ValueError("OTCharts не настроен: добавь новый OTCHARTS_API_KEY в переменные хостинга.")
    symbol = asset.upper().replace(" OTC", "").replace("/", "").replace(" ", "") + "_otc"
    allowed = {x.upper().replace(" OTC", "").replace("/", "").replace(" ", "") + "_otc" for x in ASSETS["otc"]}
    if symbol not in allowed:
        raise ValueError("OTC-инструмент не разрешён.")
    seconds = CHART_TIMEFRAME_SECONDS[timeframe]
    response = requests.get(
        f"{OTCHARTS_API}/candles",
        params={"venue": "otc", "symbol": symbol, "tf": seconds, "limit": 180},
        headers={"Authorization": f"Bearer {OTCHARTS_API_KEY}", "User-Agent": "DANTEZ-SIGNALS/1.0", "Accept": "application/json"},
        timeout=15,
    )
    if response.status_code in (401, 402, 403, 429):
        raise ValueError(f"OTCharts отклонил запрос (HTTP {response.status_code}). Проверь ключ, тариф и лимиты.")
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("open") is False:
        raise ValueError("OTC-инструмент закрыт или OTCharts вернул неверный ответ.")
    gaps = payload.get("gaps") or {}
    if isinstance(gaps, dict) and int(gaps.get("missingBars") or 0) > 0:
        raise ValueError("В OTC-истории есть пропуски свечей.")
    now = datetime.now(timezone.utc)
    result = []
    for candle in payload.get("candles", []):
        if not isinstance(candle, dict):
            continue
        try:
            stamp = int(candle["time"]) - 7200
            values = [float(candle[k]) for k in ("open", "high", "low", "close")]
            o, h, l, c = values
            if not all(math.isfinite(v) and v > 0 for v in values):
                continue
            if l > min(o, c) or h < max(o, c) or l > h:
                continue
            if stamp + seconds > now.timestamp():
                continue
            result.append({"time": stamp, "open": o, "high": h, "low": l, "close": c})
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    result.sort(key=lambda x: x["time"])
    if len(result) < 30:
        raise ValueError("OTCharts вернул недостаточно закрытых OTC-свечей.")
    age = now.timestamp() - (result[-1]["time"] + seconds)
    if age < 0 or age > seconds * 3:
        raise ValueError("Последние OTC-свечи устарели.")
    return result


def get_chart_index_candles(asset, timeframe):
    if asset not in INDEX_COMPONENTS:
        raise ValueError("Неизвестный расчётный индекс.")
    symbols = INDEX_COMPONENTS[asset]
    series = {symbol: get_binance_candles(symbol, timeframe) for symbol in symbols}
    common = set(c["time"] for c in series[symbols[0]])
    for symbol in symbols[1:]:
        common.intersection_update(c["time"] for c in series[symbol])
    times = sorted(common)
    if len(times) < 30:
        raise ValueError("Недостаточно синхронных свечей для индекса.")
    maps = {symbol: {c["time"]: c for c in series[symbol]} for symbol in symbols}
    first = times[0]
    bases = {symbol: maps[symbol][first]["close"] for symbol in symbols}
    alt_symbols = [s for s in symbols if s != "BTCUSDT"]
    output = []
    for stamp in times:
        parts = {
            symbol: {k: maps[symbol][stamp][k] / bases[symbol] * 100 for k in ("open", "high", "low", "close")}
            for symbol in symbols
        }
        if asset in ("BTC.D", "OTHERS.D"):
            btc = parts["BTCUSDT"]
            alt = {k: sum(parts[s][k] for s in alt_symbols) for k in ("open", "high", "low", "close")}
            if asset == "BTC.D":
                o = btc["open"] / (btc["open"] + alt["open"]) * 100
                c = btc["close"] / (btc["close"] + alt["close"]) * 100
                h = btc["high"] / (btc["high"] + alt["low"]) * 100
                l = btc["low"] / (btc["low"] + alt["high"]) * 100
            else:
                o = alt["open"] / (btc["open"] + alt["open"]) * 100
                c = alt["close"] / (btc["close"] + alt["close"]) * 100
                h = alt["high"] / (btc["low"] + alt["high"]) * 100
                l = alt["low"] / (btc["high"] + alt["low"]) * 100
        else:
            selected = [parts[s] for s in symbols]
            o = sum(x["open"] for x in selected) / len(selected)
            c = sum(x["close"] for x in selected) / len(selected)
            h = sum(x["high"] for x in selected) / len(selected)
            l = sum(x["low"] for x in selected) / len(selected)
        if all(math.isfinite(v) and v > 0 for v in (o, h, l, c)) and l <= min(o, c) and h >= max(o, c):
            output.append({"time": stamp // 1000, "open": o, "high": h, "low": l, "close": c})
    if len(output) < 30:
        raise ValueError("Не удалось построить свечи расчётного индекса.")
    return output


def load_chart_candles(market, asset, timeframe):
    if market not in MARKETS or timeframe not in TIMEFRAMES:
        raise ValueError("Неверный рынок или таймфрейм.")
    if market == "forex":
        if asset not in ASSETS["forex"]:
            raise ValueError("Forex-актив не разрешён.")
        candles = get_chart_forex_candles(asset, timeframe)
        source = "BiQuote Forex"
    elif market == "otc":
        if asset not in ASSETS["otc"]:
            raise ValueError("OTC-актив не разрешён.")
        candles = get_chart_otc_candles(asset, timeframe)
        source = "OTCharts OTC"
    elif market == "crypto":
        symbol = asset.replace("/", "").upper()
        if asset not in ASSETS["crypto"]:
            raise ValueError("Криптоактив не разрешён.")
        candles = [{k: (c["time"] // 1000 if k == "time" else c[k]) for k in ("time", "open", "high", "low", "close")} for c in get_binance_candles(symbol, timeframe)]
        source = "Binance Spot"
    else:
        allowed = ASSETS[market]
        if asset not in allowed:
            raise ValueError("Индекс не разрешён.")
        candles = get_chart_index_candles(asset, timeframe)
        source = "DANTEZ calculated basket / Binance Spot"
    return {"market": market, "asset": asset, "timeframe": timeframe, "source": source, "candles": candles[-150:], "updated_at": datetime.now(timezone.utc).isoformat()}


@api_app.get("/api/health")
def chart_health():
    return {"ok": True, "service": "DANTEZ SIGNALS API", "version": "1.0.0"}


@api_app.get("/api/candles")
def chart_candles(
    market: str = Query(..., min_length=3, max_length=20),
    asset: str = Query(..., min_length=3, max_length=20),
    timeframe: str = Query(..., pattern="^(M1|M5|M15)$"),
):
    try:
        return load_chart_candles(market, asset, timeframe)
    except requests.RequestException as error:
        logging.warning("Chart data provider request failed: %s", error)
        raise HTTPException(status_code=502, detail="Поставщик рыночных данных временно недоступен.")
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))


def start_chart_api():
    port = int(os.getenv("PORT", "8080"))
    config = uvicorn.Config(api_app, host="0.0.0.0", port=port, log_level="info")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="dantez-chart-api", daemon=True)
    thread.start()
    logging.info("DANTEZ chart API starting on 0.0.0.0:%s", port)


# ---------------- END LIVE CHART API ----------------


def main():
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("app", app_command))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("analyze", analyze_command))

    app.add_handler(CallbackQueryHandler(menu))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, webapp_data))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            custom_asset,
        )
    )

    start_chart_api()
    print("DANTEZ SIGNALS и Live Chart API запущены")

    app.run_polling()


if __name__ == "__main__":
    main()
    
