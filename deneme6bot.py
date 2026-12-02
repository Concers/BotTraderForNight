from __future__ import annotations
"""
Deneme6Bot - Deneme5'in sikilastirilmis paralel varyasyonu.

Farklari (deneme5bot.py ile kiyas):
  - Kaldirac: 10x (20x yerine)
  - ATR SL carpani: 1.0 (1.5 yerine)
  - Trend filtresi: close > EMA50 > EMA200 + VWAP hepsi hizali (sikilastirildi)
  - Rapor: :00/:15/:30/:45 saat-hizali 15dk pencereleri (30dk goreceli yerine)
  - Rapor icerigi: kasa + acilan (bu 15dk) + kapanan (bu 15dk) + acik poz. canli deger
  - Telegram: AYNI Bot 4 kanali (Gecemoneybot, chat 943198731)
  - KOMUT DINLEMEZ: deneme5bot ile ayni getUpdates cakismasin diye sadece bildirim

Ayri cuzdan (data/deneme6_wallet.json) ve ayri state (data/deneme6_trades.json).
"""

import json
import os
import time
import urllib.parse
import urllib.request

import numpy as np
import pandas as pd

from binance_client import BinanceClient
from wallet import Wallet
from logger_setup import setup_logger
from time_utils import tr_now_iso, tr_now_str
import config

logger = setup_logger("Deneme6Bot")

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STATE_FILE = os.path.join(DATA_DIR, "deneme6_trades.json")
WALLET_FILE = os.path.join(DATA_DIR, "deneme6_wallet.json")

LOOP_SECONDS = 15
UNIVERSE_REFRESH_MIN = 15
MIN_24H_VOLUME = 30_000_000
MARGIN_PER_TRADE = 100.0
LEVERAGE = 10
REPORT_INTERVAL_MIN = 15  # saat basi + :15/:30/:45 aligned

EMA_LEN_5M = 50
EMA_LEN_5M_LONG = 200
VWAP_LEN_5M = 50
RSI_LEN = 14
STOCH_LEN = 14
STOCH_K_SMOOTH = 3
STOCH_D_SMOOTH = 3
BB_LEN = 20
BB_STD = 2.0
ATR_LEN = 14
ATR_SL_MULT = 1.0
RVOL_LEN = 20
RVOL_MIN = 1.5
STOCH_OVERSOLD = 20.0
STOCH_OVERBOUGHT = 80.0
TICK_BUFFER_PCT = 0.0001  # %0.01 — giris mumu low/high disina bir tik

PRIORITY_COINS = [
    "RENDERUSDT", "TAOUSDT", "HYPEUSDT", "PEPEUSDT", "DOGEUSDT",
    "AVAXUSDT", "BULLAUSDT", "GUAUSDT", "EDGEUSDT",
    # 2026-04-22 analiz sonrasi eklenen en verimliler (whitelist):
    "HIGHUSDT", "SPKUSDT", "DEXEUSDT", "PIEVERSEUSDT",
]

# v2: Kalici blacklist — 2 art arda kayipta coin kalici olarak isleme kapanir
COIN_LISTS_FILE = os.path.join(DATA_DIR, "deneme6_coin_lists.json")
CONSEC_LOSS_BLACKLIST_LIMIT = 2

TG_TAG = "[D6]"  # mesajlarin basinda, deneme5'ten ayirt etmek icin


# ============================================================
# Teknik indicator yardimcilari (saf pandas/numpy)
# ============================================================

def ema(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(span=length, adjust=False).mean()


def rolling_vwap(df: pd.DataFrame, length: int) -> pd.Series:
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = typical * df["volume"]
    return pv.rolling(length).sum() / df["volume"].rolling(length).sum()


def rsi(series: pd.Series, length: int = RSI_LEN) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def stochrsi_k_d(series: pd.Series) -> tuple[pd.Series, pd.Series]:
    r = rsi(series, RSI_LEN)
    lo = r.rolling(STOCH_LEN).min()
    hi = r.rolling(STOCH_LEN).max()
    rng = (hi - lo).replace(0, np.nan)
    raw = ((r - lo) / rng) * 100.0
    k = raw.rolling(STOCH_K_SMOOTH).mean()
    d = k.rolling(STOCH_D_SMOOTH).mean()
    return k, d


def bollinger(series: pd.Series, length: int = BB_LEN,
              std_mult: float = BB_STD) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = series.rolling(length).mean()
    std = series.rolling(length).std()
    upper = mid + std_mult * std
    lower = mid - std_mult * std
    return upper, mid, lower


def atr(df: pd.DataFrame, length: int = ATR_LEN) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / length, adjust=False).mean()


# ============================================================
# Telegram (sadece gonderim, deneme5 ile getUpdates cakismamasi icin)
# ============================================================

def send_telegram(text: str) -> bool:
    token = config.TELEGRAM_BOT_TOKEN_4
    chat_id = config.TELEGRAM_CHAT_ID_4
    if not token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        }).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception as e:
        logger.warning(f"Telegram gonderilemedi: {e}")
        return False


# ============================================================
# Position
# ============================================================

class Position:
    def __init__(self, symbol: str, side: str, entry_price: float,
                 quantity: float, stop_price: float, leverage: int = LEVERAGE):
        self.symbol = symbol
        self.side = side
        self.entry_price = entry_price
        self.quantity = quantity
        self.stop_price = stop_price
        self.leverage = leverage
        self.entry_time = time.time()
        self.best_price = entry_price

    def check_stop(self, price: float) -> bool:
        if self.side == "BUY":
            return price <= self.stop_price
        return price >= self.stop_price

    def profit_pct(self, price: float) -> float:
        if self.side == "BUY":
            return (price - self.entry_price) / self.entry_price * 100
        return (self.entry_price - price) / self.entry_price * 100

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol, "side": self.side,
            "entry_price": self.entry_price, "quantity": self.quantity,
            "stop_price": self.stop_price, "leverage": self.leverage,
            "entry_time": self.entry_time, "best_price": self.best_price,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        lev = d.get("leverage", LEVERAGE)
        p = cls(d["symbol"], d["side"], d["entry_price"],
                d["quantity"], d["stop_price"], leverage=lev)
        p.entry_time = d.get("entry_time", time.time())
        p.best_price = d.get("best_price", p.entry_price)
        return p


# ============================================================
# Bot
# ============================================================

class Deneme6Bot:
    def __init__(self):
        self.binance = BinanceClient()
        self.wallet = Wallet(
            wallet_file=WALLET_FILE, initial_balance=1000.0,
            leverage=LEVERAGE,
        )
        self.positions: dict[str, Position] = {}
        self.universe: list[str] = []
        self.last_universe_refresh = 0.0
        self.last_signal_candle: dict[str, int] = {}
        self.recent_closes: list[dict] = []
        self.recent_opens: list[dict] = []
        self.last_report_quarter: tuple | None = None
        self.bot_start_time = int(time.time())
        # v2: kalici blacklist + art arda kayip sayaci (fee drag azalt)
        self.blacklist: set[str] = set()
        self.consec_losses: dict[str, int] = {}
        self._load_state()
        self._load_coin_lists()

    # -------- coin lists (blacklist persistence) --------
    def _load_coin_lists(self):
        if not os.path.exists(COIN_LISTS_FILE):
            self._save_coin_lists()
            return
        try:
            with open(COIN_LISTS_FILE) as f:
                data = json.load(f)
            self.blacklist = set(data.get("blacklist", []))
            if self.blacklist:
                logger.info(
                    f"BLACKLIST yuklendi ({len(self.blacklist)} coin): "
                    f"{sorted(self.blacklist)}"
                )
        except Exception as e:
            logger.warning(f"coin_lists yuklenemedi: {e}")

    def _save_coin_lists(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        data = {
            "blacklist": sorted(self.blacklist),
            "whitelist": [
                "HIGHUSDT", "SPKUSDT", "DEXEUSDT", "PIEVERSEUSDT", "EDGEUSDT",
            ],
        }
        with open(COIN_LISTS_FILE, "w") as f:
            json.dump(data, f, indent=2)

    # -------- state IO --------
    def _save_state(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        data = {s: p.to_dict() for s, p in self.positions.items()}
        with open(STATE_FILE, "w") as f:
            json.dump(data, f, indent=2)

    def _load_state(self):
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE) as f:
                data = json.load(f)
            for sym, d in data.items():
                self.positions[sym] = Position.from_dict(d)
            if self.positions:
                logger.info(
                    f"RECOVERY: {len(self.positions)} acik pozisyon yuklendi: "
                    f"{', '.join(self.positions.keys())}"
                )
        except Exception as e:
            logger.error(f"State yuklenemedi: {e}")

    # -------- market data --------
    def _current_price(self, symbol: str) -> float:
        try:
            ticker = self.binance.public_client.ticker_price(symbol=symbol)
            return float(ticker["price"])
        except Exception as e:
            logger.debug(f"Fiyat alinamadi ({symbol}): {e}")
            return 0.0

    def refresh_universe(self):
        try:
            futures_syms = set(self.binance.get_all_futures_symbols())
            tickers = self.binance.public_client.ticker_24hr_price_change()
            volumes = {
                t["symbol"]: float(t.get("quoteVolume", 0)) for t in tickers
                if t["symbol"] in futures_syms
            }
            priority = [s for s in PRIORITY_COINS if s in futures_syms]
            missing = [s for s in PRIORITY_COINS if s not in futures_syms]
            similar = sorted(
                sym for sym, vol in volumes.items()
                if vol >= MIN_24H_VOLUME and sym not in priority
            )
            self.universe = priority + similar
            self.last_universe_refresh = time.time()
            logger.info(
                f"Evren: {len(priority)} oncelik + {len(similar)} benzer "
                f"(24h vol >= ${MIN_24H_VOLUME/1e6:.0f}M) = {len(self.universe)} toplam"
            )
            if missing:
                logger.warning(
                    f"Oncelik listesinde Binance futures'ta bulunmayanlar: {missing}"
                )
        except Exception as e:
            logger.error(f"Evren yenilenemedi: {e}")

    # -------- signal --------
    def check_signal(self, symbol: str):
        # v2: kalici blacklist - 2 art arda kayiptan sonra coin kapali
        if symbol in self.blacklist:
            return None
        df5 = self.binance.get_klines(symbol, "5m", limit=EMA_LEN_5M_LONG + 10)
        if df5.empty or len(df5) < EMA_LEN_5M_LONG + 2:
            return None

        last_close_5m = float(df5["close"].iloc[-2])
        ema50 = ema(df5["close"], EMA_LEN_5M).iloc[-2]
        ema200 = ema(df5["close"], EMA_LEN_5M_LONG).iloc[-2]
        vwap_v = rolling_vwap(df5, VWAP_LEN_5M).iloc[-2]
        if pd.isna(ema50) or pd.isna(ema200) or pd.isna(vwap_v):
            return None

        if (last_close_5m > ema50 > ema200) and last_close_5m > vwap_v:
            trend = "BULL"
        elif (last_close_5m < ema50 < ema200) and last_close_5m < vwap_v:
            trend = "BEAR"
        else:
            return None

        df1 = self.binance.get_klines(symbol, "1m", limit=max(RVOL_LEN, STOCH_LEN + RSI_LEN) + 20)
        if df1.empty or len(df1) < RVOL_LEN + 5:
            return None

        last_closed = df1.iloc[-2]
        candle_ts = int(last_closed["open_time"].timestamp())
        if self.last_signal_candle.get(symbol) == candle_ts:
            return None

        prev_vol = df1["volume"].iloc[-(RVOL_LEN + 2):-2]
        avg_vol = float(prev_vol.mean())
        if avg_vol <= 0:
            return None
        rvol = float(last_closed["volume"]) / avg_vol
        if rvol < RVOL_MIN:
            return None

        k, _d = stochrsi_k_d(df1["close"])
        k_last = k.iloc[-2]
        if pd.isna(k_last):
            return None

        side = None
        if trend == "BULL" and k_last < STOCH_OVERSOLD:
            side = "BUY"
        elif trend == "BEAR" and k_last > STOCH_OVERBOUGHT:
            side = "SELL"
        if side is None:
            return None

        self.last_signal_candle[symbol] = candle_ts
        atr_val = atr(df1, ATR_LEN).iloc[-2]
        if pd.isna(atr_val) or atr_val <= 0:
            return None

        entry_low = float(last_closed["low"])
        entry_high = float(last_closed["high"])
        entry_price = float(last_closed["close"])
        logger.info(
            f"SIGNAL {side}: {symbol} | trend:{trend} | k:{k_last:.1f} | "
            f"rvol:{rvol:.2f} | atr:{atr_val:.6f}"
        )
        return side, entry_price, entry_low, entry_high, float(atr_val)

    # -------- open/close --------
    def _compute_stop(self, side: str, entry_price: float, entry_low: float,
                      entry_high: float, atr_val: float) -> float:
        if side == "BUY":
            wick_stop = entry_low * (1 - TICK_BUFFER_PCT)
            atr_stop = entry_price - atr_val * ATR_SL_MULT
            return min(wick_stop, atr_stop)
        wick_stop = entry_high * (1 + TICK_BUFFER_PCT)
        atr_stop = entry_price + atr_val * ATR_SL_MULT
        return max(wick_stop, atr_stop)

    def open_position(self, symbol: str, side: str, price: float,
                      entry_low: float, entry_high: float, atr_val: float):
        if symbol in self.positions:
            return
        if not self.wallet.can_open_trade():
            return
        stop = self._compute_stop(side, price, entry_low, entry_high, atr_val)
        quantity = (MARGIN_PER_TRADE * LEVERAGE) / price
        pos = Position(symbol, side, price, quantity, stop, leverage=LEVERAGE)
        if not self.wallet.open_trade(symbol, side, price):
            return
        self.positions[symbol] = pos
        self.recent_opens.append({
            "symbol": symbol, "side": side, "entry_price": price,
            "stop_price": stop, "entry_time": time.time(),
        })
        self._save_state()
        arrow = "LONG" if side == "BUY" else "SHORT"
        url = f"https://www.binance.com/en/futures/{symbol}"
        stop_dist_pct = abs(price - stop) / price * 100
        logger.info(
            f"ACILDI: {symbol} {side} @ {price:.6f} | qty:{quantity:.4f} | "
            f"stop:{stop:.6f} (%{stop_dist_pct:.2f} uzak)"
        )
        send_telegram(
            f"<b>{TG_TAG} ACILDI {arrow}</b> <a href=\"{url}\"><b>{symbol}</b></a>\n"
            f"Giris: <code>{price:.6f}</code>\n"
            f"Miktar: {quantity:.4f}\n"
            f"Stop: <code>{stop:.6f}</code> (%{stop_dist_pct:.2f} uzak)\n"
            f"Kasa: ${self.wallet.available_balance:.2f} / ${self.wallet.total_balance:.2f}"
        )

    def _close_position(self, symbol: str, price: float, reason: str):
        pos = self.positions.get(symbol)
        if not pos:
            return
        pnl_pct = pos.profit_pct(price)
        pnl_dollar = self.wallet.close_trade(
            symbol, pos.side, pos.entry_price, price,
            f"{reason} | Kar %{pnl_pct:+.2f}",
            leverage=pos.leverage,
        )
        self.positions.pop(symbol, None)
        self.recent_closes.append({
            "symbol": symbol, "side": pos.side,
            "pnl_dollar": pnl_dollar or 0.0, "pnl_pct": pnl_pct,
            "reason": reason,
        })
        emoji = "KAR" if pnl_dollar and pnl_dollar > 0 else "ZARAR"
        logger.info(f"KAPANDI: {symbol} | {reason} | %{pnl_pct:+.2f}")
        url = f"https://www.binance.com/en/futures/{symbol}"
        send_telegram(
            f"<b>{TG_TAG} KAPANDI</b> <a href=\"{url}\"><b>{symbol}</b></a> - {emoji}\n"
            f"Sebep: {reason}\n"
            f"Giris: <code>{pos.entry_price:.6f}</code>\n"
            f"Cikis: <code>{price:.6f}</code>\n"
            f"PnL: <b>${pnl_dollar:+.2f}</b> (%{pnl_pct:+.2f})\n"
            f"Kasa: ${self.wallet.total_balance:.2f}"
        )

    def manage_positions(self):
        pnl_log = []
        for symbol, pos in list(self.positions.items()):
            price = self._current_price(symbol)
            if price <= 0:
                continue
            pnl_log.append(f"{symbol}:%{pos.profit_pct(price):+.1f}")

            if pos.check_stop(price):
                self._close_position(symbol, price, "STOP_LOSS")
                continue

            df1 = self.binance.get_klines(symbol, "1m", limit=max(BB_LEN, STOCH_LEN + RSI_LEN) + 10)
            if df1.empty or len(df1) < BB_LEN + 2:
                continue

            upper, _mid, lower = bollinger(df1["close"], BB_LEN, BB_STD)
            k, _d = stochrsi_k_d(df1["close"])
            last_high = float(df1["high"].iloc[-1])
            last_low = float(df1["low"].iloc[-1])
            u_last = upper.iloc[-1]
            l_last = lower.iloc[-1]
            k_last = k.iloc[-1]

            if pos.side == "BUY":
                bb_hit = not pd.isna(u_last) and last_high >= float(u_last)
                stoch_reverse = not pd.isna(k_last) and k_last >= STOCH_OVERBOUGHT
                if bb_hit:
                    self._close_position(symbol, price, "TP_BB_UST")
                    continue
                if stoch_reverse:
                    self._close_position(symbol, price, "TP_STOCH_REVERSE")
                    continue
            else:
                bb_hit = not pd.isna(l_last) and last_low <= float(l_last)
                stoch_reverse = not pd.isna(k_last) and k_last <= STOCH_OVERSOLD
                if bb_hit:
                    self._close_position(symbol, price, "TP_BB_ALT")
                    continue
                if stoch_reverse:
                    self._close_position(symbol, price, "TP_STOCH_REVERSE")
                    continue

        if self.positions:
            self._save_state()
        if pnl_log:
            logger.info(f"MONITOR: {' | '.join(pnl_log)}")

    def scan(self):
        for symbol in self.universe:
            if symbol in self.positions:
                continue
            if not self.wallet.can_open_trade():
                logger.info("Kasa yetersiz, tarama kesildi.")
                break
            try:
                result = self.check_signal(symbol)
            except Exception as e:
                logger.debug(f"{symbol} signal hatasi: {e}")
                continue
            if not result:
                continue
            side, price, elo, ehi, atr_val = result
            self.open_position(symbol, side, price, elo, ehi, atr_val)

    # -------- quarter-hour aligned reporting --------
    def _current_quarter_key(self) -> tuple:
        t = time.localtime()
        return (t.tm_year, t.tm_yday, t.tm_hour, t.tm_min // 15)

    def _quarter_label(self) -> str:
        t = time.localtime()
        q_start_min = (t.tm_min // 15) * 15
        end_min = q_start_min + 15
        end_hour = t.tm_hour + (1 if end_min == 60 else 0)
        end_min = end_min % 60
        return f"{t.tm_hour:02d}:{q_start_min:02d} - {end_hour:02d}:{end_min:02d}"

    def send_status_report(self):
        lines = [f"<b>{TG_TAG} DENEME6 · 15 DK OZET</b> · {self._quarter_label()}",
                 "------------------"]

        w = self.wallet.data
        total_pnl_pct = (
            (w["balance"] - w["initial_balance"]) / w["initial_balance"] * 100
            if w["initial_balance"] else 0
        )
        lines.append(
            f"\n<b>KASA</b>\n"
            f"Bakiye: <b>${w['balance']:.2f}</b> "
            f"(${w['total_pnl']:+.2f} · %{total_pnl_pct:+.1f})\n"
            f"Kullanilabilir: ${self.wallet.available_balance:.2f} "
            f"(Reserved: ${w['reserved']:.2f})\n"
            f"Toplam islem: {w['total_trades']} · "
            f"Kazanan:{w['wins']} Kaybeden:{w['losses']}"
        )

        if self.recent_opens:
            lines.append(
                f"\n<b>ACILAN (bu 15dk)</b> · {len(self.recent_opens)} islem"
            )
            for o in self.recent_opens[-15:]:
                coin = o["symbol"].replace("USDT", "")
                url = f"https://www.binance.com/en/futures/{o['symbol']}"
                side_s = "L" if o["side"] == "BUY" else "S"
                lines.append(
                    f"> <a href=\"{url}\">{coin}</a> {side_s} @ "
                    f"<code>{o['entry_price']:.6f}</code> · "
                    f"SL <code>{o['stop_price']:.6f}</code>"
                )
        else:
            lines.append(f"\n<b>ACILAN (bu 15dk)</b>: yok")

        if self.recent_closes:
            kar = sum(1 for c in self.recent_closes if c["pnl_dollar"] > 0)
            zarar = sum(1 for c in self.recent_closes if c["pnl_dollar"] <= 0)
            net = sum(c["pnl_dollar"] for c in self.recent_closes)
            lines.append(
                f"\n<b>KAPANAN (bu 15dk)</b> · "
                f"{len(self.recent_closes)} islem · K:{kar} Z:{zarar} · "
                f"Net <b>${net:+.2f}</b>"
            )
            for c in self.recent_closes[-15:]:
                coin = c["symbol"].replace("USDT", "")
                url = f"https://www.binance.com/en/futures/{c['symbol']}"
                side_s = "L" if c["side"] == "BUY" else "S"
                tag = "+" if c["pnl_dollar"] > 0 else "-"
                lines.append(
                    f"{tag} <a href=\"{url}\">{coin}</a> {side_s} · "
                    f"<b>${c['pnl_dollar']:+.2f}</b> (%{c['pnl_pct']:+.2f}) · {c['reason']}"
                )
        else:
            lines.append(f"\n<b>KAPANAN (bu 15dk)</b>: yok")

        if self.positions:
            lines.append(f"\n<b>ACIK POZISYONLAR</b> ({len(self.positions)})")
            for symbol, pos in self.positions.items():
                price = self._current_price(symbol)
                if price <= 0:
                    continue
                coin = symbol.replace("USDT", "")
                url = f"https://www.binance.com/en/futures/{symbol}"
                side_s = "L" if pos.side == "BUY" else "S"
                pct = pos.profit_pct(price)
                pnl_dollar = (pct / 100) * (MARGIN_PER_TRADE * pos.leverage)
                value = MARGIN_PER_TRADE + pnl_dollar
                if pos.side == "BUY":
                    stop_dist = (price - pos.stop_price) / price * 100
                else:
                    stop_dist = (pos.stop_price - price) / price * 100
                tag = "+" if pct > 0 else "-"
                lines.append(
                    f"{tag} <a href=\"{url}\">{coin}</a> {side_s} · "
                    f"<b>%{pct:+.2f}</b> · Deger: <b>${value:.2f}</b> "
                    f"(${pnl_dollar:+.2f}) · Stop: %{stop_dist:.2f} uzak"
                )
        else:
            lines.append(f"\n<b>ACIK POZISYONLAR</b>: yok")

        send_telegram("\n".join(lines))
        self.recent_closes.clear()
        self.recent_opens.clear()

    # -------- loop --------
    def run(self):
        logger.info(
            f"Deneme6Bot baslatildi | {tr_now_iso()} | "
            f"Marjin:${MARGIN_PER_TRADE} x{LEVERAGE} | Loop:{LOOP_SECONDS}s"
        )
        logger.info(f"Kasa: ${self.wallet.total_balance:.2f}")
        send_telegram(
            f"<b>{TG_TAG} Deneme6Bot BASLATILDI (siki mod)</b>\n"
            f"Strateji: 5m trend (EMA50+EMA200+VWAP) + 1m StochRSI + RVOL tetik\n"
            f"TP: BB / StochRSI ters · SL: wick + ATR*{ATR_SL_MULT} koruyucu\n"
            f"Marjin: ${MARGIN_PER_TRADE} x{LEVERAGE} = ${MARGIN_PER_TRADE*LEVERAGE}\n"
            f"Loop: {LOOP_SECONDS}s | Rapor: :00/:15/:30/:45 hizali\n"
            f"Oncelik: {len(PRIORITY_COINS)} coin + benzerleri\n"
            f"Kasa: ${self.wallet.total_balance:.2f}\n"
            f"<i>Not: sadece bildirim gonderir, komut dinlemez.</i>"
        )
        self.refresh_universe()
        self.last_report_quarter = self._current_quarter_key()
        while True:
            try:
                if time.time() - self.last_universe_refresh > UNIVERSE_REFRESH_MIN * 60:
                    self.refresh_universe()
                self.manage_positions()
                self.scan()
                q = self._current_quarter_key()
                if q != self.last_report_quarter:
                    try:
                        self.send_status_report()
                    except Exception as e:
                        logger.warning(f"Status rapor hatasi: {e}")
                    self.last_report_quarter = q
            except KeyboardInterrupt:
                logger.info("Kapatiliyor...")
                break
            except Exception as e:
                logger.error(f"Dongu hatasi: {e}", exc_info=True)
            time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    Deneme6Bot().run()
