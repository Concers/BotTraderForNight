from __future__ import annotations
"""
Deneme5Bot v2 - Coklu zaman dilimi (5m trend + 1m tetik) StochRSI + RVOL stratejisi.

v2 iyilestirmeleri (21 Nisan 2026 wallet analizi sonrasi):
  1) Saatlik filtre: TR 23:00-06:59 arasi yeni pozisyon acilmaz (gece likidite dusuk).
  2) Sert SELL filtresi: SELL icin RVOL esigi 2.2, EMA50'den min %0.5 uzaklik sarti.
  3) Coin cooldown: bir coin kaybettikten sonra 45dk, 2 art arda kayipta 180dk yeni giris yok.
  4) Erken satis koruma: StochRSI reverse sadece pozisyon >= %+1.0 kar iken kapatir;
     trailing stop (best'ten %0.4 geri cekilince) eklendi. BB tam kapama onceligini korur.
  5) Giris sinyali siki: K/D capraz teyidi, ATR/price min %0.2, RVOL 1.8 (LONG) / 2.2 (SHORT).

Strateji ozeti:
  Evren:
    - Oncelik: 9 coin (RENDER, TAO, HYPE, PEPE, DOGE, AVAX, BULLA, GUA, EDGE)
    - Ek: Binance USDT perpetual + 24h hacim >= $30M
  5m Trend filtresi:
    - BULL (LONG uygun): kapanis > EMA50 VE kapanis > VWAP(rolling 50)
    - BEAR (SHORT uygun): kapanis < EMA50 VE kapanis < VWAP(rolling 50)
    - SELL icin ek: kapanis EMA50'den >= %0.5 asagida
  1m Tetik:
    - RVOL(20): LONG >= 1.8, SHORT >= 2.2
    - LONG: StochRSI K < 20 VE K > D (ters donus basladi)
    - SHORT: StochRSI K > 80 VE K < D (ters donus basladi)
    - ATR(14)/price >= %0.2 (squeeze engel), mum basina dedupe
  TP:
    - BB ust/alt (tam kapama) - en karli cikis, oncelikli
    - Trailing: best_price'tan %0.4 geri cekilirse (min %1 kar aktive)
    - StochRSI ters: sadece pozisyon %+1.0 ustuyse
  SL:
    - LONG: min(giris mumu low - 0.01%, entry - ATR*1.5)
    - SHORT: max(giris mumu high + 0.01%, entry + ATR*1.5)
  Pozisyon:
    - $100 marjin x 20x = $2000 notional, SINIRSIZ acik islem
    - Loop 15s, evren yenileme 15dk
    - Telegram Bot 4 (Gecemoneybot, chat 943198731)
"""

import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime

import numpy as np
import pandas as pd

from binance_client import BinanceClient
from wallet import Wallet
from logger_setup import setup_logger
from time_utils import tr_now_iso, tr_now_str
import config

logger = setup_logger("Deneme5Bot")

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STATE_FILE = os.path.join(DATA_DIR, "deneme5_trades.json")
WALLET_FILE = os.path.join(DATA_DIR, "deneme5_wallet.json")

LOOP_SECONDS = 15
UNIVERSE_REFRESH_MIN = 15
MIN_24H_VOLUME = 30_000_000
MARGIN_PER_TRADE = 100.0
LEVERAGE = 20
REPORT_INTERVAL_MIN = 30

EMA_LEN_5M = 50
VWAP_LEN_5M = 50
RSI_LEN = 14
STOCH_LEN = 14
STOCH_K_SMOOTH = 3
STOCH_D_SMOOTH = 3
BB_LEN = 20
BB_STD = 2.0
ATR_LEN = 14
ATR_SL_MULT = 1.5
RVOL_LEN = 20
STOCH_OVERSOLD = 20.0
STOCH_OVERBOUGHT = 80.0
TICK_BUFFER_PCT = 0.0001  # %0.01 — giris mumu low/high disina bir tik

# === v2 giris kalitesi filtreleri (21.04.2026 analizi sonrasi) ===
# Saatlik blok: TR 23:00-06:59 (gece likidite dusuk, en cok zararin oldugu saatler)
BLOCKED_HOURS = {23, 0, 1, 2, 3, 4, 5, 6}
# Yon bazli RVOL: SELL tarafi win rate %39 -> daha sert esik
RVOL_MIN_BUY = 1.8
RVOL_MIN_SELL = 2.2
# Squeeze engeli: ATR/price bu esigin altindaysa hareket yok demek
ATR_PCT_MIN = 0.002  # %0.2
# SELL icin EMA50'den minimum uzaklik (momentum teyidi)
SELL_EMA_DIST_PCT = 0.005  # %0.5
# Coin cooldown: kaybeden sembole tekrar girmeden beklenecek sureler
SYMBOL_COOLDOWN_MIN = 45
SYMBOL_COOLDOWN_2LOSS_MIN = 180

# === v2 cikis kalitesi (erken satis onleme) ===
# Trailing stop: best_price bu seviyeye ulasinca aktif
TRAILING_ACTIVATE_PCT = 1.0  # %1 kar
# Best'ten bu kadar geri cekilince kapa
TRAILING_GIVEBACK_PCT = 0.4  # %0.4
# StochRSI reverse cikisi sadece bu karin ustundeyken tetiklensin
STOCH_REVERSE_MIN_PROFIT = 1.0  # %1

PRIORITY_COINS = [
    "RENDERUSDT", "TAOUSDT", "HYPEUSDT", "PEPEUSDT", "DOGEUSDT",
    "AVAXUSDT", "BULLAUSDT", "GUAUSDT", "EDGEUSDT",
]


# ============================================================
# Teknik indicator yardimcilari (saf pandas/numpy, bagimlilik yok)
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
    """StochRSI K (smoothed) ve D — hepsi 0-100 araliginda."""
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
# Telegram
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
        # Geriye uyumluluk: leverage field'i yoksa bu pozisyon eski 20x doneminden
        lev = d.get("leverage", 20)
        p = cls(d["symbol"], d["side"], d["entry_price"],
                d["quantity"], d["stop_price"], leverage=lev)
        p.entry_time = d.get("entry_time", time.time())
        p.best_price = d.get("best_price", p.entry_price)
        return p


# ============================================================
# Bot
# ============================================================

class Deneme5Bot:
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
        self.last_report_ts = time.time()
        self.last_update_id = 0
        self.bot_start_time = int(time.time())
        # v2: coin cooldown takibi
        self.symbol_cooldown_until: dict[str, float] = {}
        self.symbol_consecutive_losses: dict[str, int] = {}
        self._load_state()

    # -------- v2 yardimcilari --------
    def _hour_blocked(self) -> bool:
        """TR saati BLOCKED_HOURS icindeyse True."""
        try:
            h = datetime.fromisoformat(tr_now_iso()).hour
        except Exception:
            return False
        return h in BLOCKED_HOURS

    def _in_cooldown(self, symbol: str) -> bool:
        until = self.symbol_cooldown_until.get(symbol, 0.0)
        return until > time.time()

    def _register_close_result(self, symbol: str, pnl_dollar: float) -> None:
        """Kayip sonrasi cooldown uygula, kar sonrasi sayaci sifirla."""
        if pnl_dollar is None:
            return
        if pnl_dollar <= 0:
            losses = self.symbol_consecutive_losses.get(symbol, 0) + 1
            self.symbol_consecutive_losses[symbol] = losses
            mins = SYMBOL_COOLDOWN_2LOSS_MIN if losses >= 2 else SYMBOL_COOLDOWN_MIN
            self.symbol_cooldown_until[symbol] = time.time() + mins * 60
            logger.info(
                f"COOLDOWN: {symbol} {mins}dk ({losses}. art arda kayip)"
            )
        else:
            self.symbol_consecutive_losses[symbol] = 0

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
            # Priority first (available on futures, any volume)
            priority = [s for s in PRIORITY_COINS if s in futures_syms]
            missing = [s for s in PRIORITY_COINS if s not in futures_syms]
            # Similar: $30M+ volume, not already in priority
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
        """5m trend + 1m tetik. (side, price, entry_low, entry_high, atr_val) veya None.

        v2 filtreleri: saat blogu, coin cooldown, K/D capraz teyidi, yon bazli RVOL,
        SELL icin EMA50 mesafe sarti, ATR/price min esigi.
        """
        # 1) Saat filtresi - gece likidite dusuk
        if self._hour_blocked():
            return None
        # 2) Coin cooldown - kaybeden sembole hemen geri donme
        if self._in_cooldown(symbol):
            return None

        df5 = self.binance.get_klines(symbol, "5m", limit=EMA_LEN_5M + 10)
        if df5.empty or len(df5) < EMA_LEN_5M + 2:
            return None

        # Son kapali 5m: iloc[-2]. Trend o bara gore.
        last_close_5m = float(df5["close"].iloc[-2])
        ema50 = ema(df5["close"], EMA_LEN_5M).iloc[-2]
        vwap_v = rolling_vwap(df5, VWAP_LEN_5M).iloc[-2]
        if pd.isna(ema50) or pd.isna(vwap_v):
            return None

        if last_close_5m > ema50 and last_close_5m > vwap_v:
            trend = "BULL"
        elif last_close_5m < ema50 and last_close_5m < vwap_v:
            trend = "BEAR"
        else:
            return None

        # 3) SELL icin ek EMA50 mesafe teyidi (zayif BEAR'da short acma)
        if trend == "BEAR":
            ema_dist = (float(ema50) - last_close_5m) / float(ema50)
            if ema_dist < SELL_EMA_DIST_PCT:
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
        # 4) Yon bazli RVOL: SELL daha sert
        rvol_min = RVOL_MIN_SELL if trend == "BEAR" else RVOL_MIN_BUY
        if rvol < rvol_min:
            return None

        k, d = stochrsi_k_d(df1["close"])
        k_last = k.iloc[-2]
        d_last = d.iloc[-2]
        if pd.isna(k_last) or pd.isna(d_last):
            return None

        # 5) K/D capraz teyidi: donus basladigini dogrula (rasgele esik vurusu degil)
        side = None
        if trend == "BULL" and k_last < STOCH_OVERSOLD and k_last > d_last:
            side = "BUY"
        elif trend == "BEAR" and k_last > STOCH_OVERBOUGHT and k_last < d_last:
            side = "SELL"
        if side is None:
            return None

        # 6) ATR/price min: squeeze icinde trade yok
        atr_val = atr(df1, ATR_LEN).iloc[-2]
        if pd.isna(atr_val) or atr_val <= 0:
            return None
        entry_price = float(last_closed["close"])
        atr_pct = float(atr_val) / entry_price
        if atr_pct < ATR_PCT_MIN:
            return None

        self.last_signal_candle[symbol] = candle_ts
        entry_low = float(last_closed["low"])
        entry_high = float(last_closed["high"])
        logger.info(
            f"SIGNAL {side}: {symbol} | trend:{trend} | k:{k_last:.1f} d:{d_last:.1f} | "
            f"rvol:{rvol:.2f} (>={rvol_min}) | atr%:{atr_pct*100:.2f}"
        )
        return side, entry_price, entry_low, entry_high, float(atr_val)

    # -------- open/close --------
    def _compute_stop(self, side: str, entry_price: float, entry_low: float,
                      entry_high: float, atr_val: float) -> float:
        """LONG: daha uzak (koruyucu) olan = min(low*(1-buf), entry-atr*1.5)."""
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
        self._save_state()
        arrow = "LONG" if side == "BUY" else "SHORT"
        url = f"https://www.binance.com/en/futures/{symbol}"
        stop_dist_pct = abs(price - stop) / price * 100
        logger.info(
            f"ACILDI: {symbol} {side} @ {price:.6f} | qty:{quantity:.4f} | "
            f"stop:{stop:.6f} (%{stop_dist_pct:.2f} uzak)"
        )
        send_telegram(
            f"<b>ACILDI {arrow}</b> <a href=\"{url}\"><b>{symbol}</b></a>\n"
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
        self._register_close_result(symbol, pnl_dollar or 0.0)
        self.recent_closes.append({
            "symbol": symbol, "side": pos.side,
            "pnl_dollar": pnl_dollar or 0.0, "pnl_pct": pnl_pct,
            "reason": reason,
        })
        emoji = "KAR" if pnl_dollar and pnl_dollar > 0 else "ZARAR"
        logger.info(f"KAPANDI: {symbol} | {reason} | %{pnl_pct:+.2f}")
        url = f"https://www.binance.com/en/futures/{symbol}"
        send_telegram(
            f"<b>KAPANDI</b> <a href=\"{url}\"><b>{symbol}</b></a> - {emoji}\n"
            f"Sebep: {reason}\n"
            f"Giris: <code>{pos.entry_price:.6f}</code>\n"
            f"Cikis: <code>{price:.6f}</code>\n"
            f"PnL: <b>${pnl_dollar:+.2f}</b> (%{pnl_pct:+.2f})\n"
            f"Kasa: ${self.wallet.total_balance:.2f}"
        )

    def manage_positions(self):
        """Her acik pozisyon icin TP/SL kontrol.

        Oncelik sirasi:
          1) STOP_LOSS
          2) TP_BB_UST / TP_BB_ALT (en karli cikis, ortalama $33 - $17)
          3) TP_TRAIL (best'ten %0.4 geri cekilince, en az %1 kar ustunde)
          4) TP_STOCH_REVERSE (sadece pozisyon %+1.0 ustundeyken - erken satis engeli)
        """
        pnl_log = []
        for symbol, pos in list(self.positions.items()):
            price = self._current_price(symbol)
            if price <= 0:
                continue
            pnl_log.append(f"{symbol}:%{pos.profit_pct(price):+.1f}")

            # SL her zaman oncelikli
            if pos.check_stop(price):
                self._close_position(symbol, price, "STOP_LOSS")
                continue

            # Best price'i guncelle - trailing hesabi icin
            if pos.side == "BUY":
                if price > pos.best_price:
                    pos.best_price = price
            else:
                if price < pos.best_price:
                    pos.best_price = price

            current_pct = pos.profit_pct(price)
            best_pct = pos.profit_pct(pos.best_price)

            # TP kontrolu: 1m'den BB + StochRSI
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

            # 1. oncelik: BB (en karli cikis, oncelikli)
            if pos.side == "BUY":
                bb_hit = not pd.isna(u_last) and last_high >= float(u_last)
                if bb_hit:
                    self._close_position(symbol, price, "TP_BB_UST")
                    continue
            else:
                bb_hit = not pd.isna(l_last) and last_low <= float(l_last)
                if bb_hit:
                    self._close_position(symbol, price, "TP_BB_ALT")
                    continue

            # 2. oncelik: Trailing stop - best'ten TRAILING_GIVEBACK_PCT geri cekilince
            if best_pct >= TRAILING_ACTIVATE_PCT and (best_pct - current_pct) >= TRAILING_GIVEBACK_PCT:
                self._close_position(symbol, price, "TP_TRAIL")
                continue

            # 3. oncelik: StochRSI reverse - sadece yeterli kar varsa (erken satis engeli)
            if pos.side == "BUY":
                stoch_reverse = not pd.isna(k_last) and k_last >= STOCH_OVERBOUGHT
            else:
                stoch_reverse = not pd.isna(k_last) and k_last <= STOCH_OVERSOLD
            if stoch_reverse and current_pct >= STOCH_REVERSE_MIN_PROFIT:
                self._close_position(symbol, price, "TP_STOCH_REVERSE")
                continue

        if self.positions:
            self._save_state()
        if pnl_log:
            logger.info(f"MONITOR: {' | '.join(pnl_log)}")

    # -------- scan --------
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

    # -------- telegram cmd --------
    def check_telegram_commands(self):
        token = config.TELEGRAM_BOT_TOKEN_4
        chat_id = config.TELEGRAM_CHAT_ID_4
        if not token or not chat_id:
            return
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            params = urllib.parse.urlencode({
                "offset": self.last_update_id + 1, "timeout": 0,
            })
            with urllib.request.urlopen(f"{url}?{params}", timeout=5) as resp:
                data = json.loads(resp.read())
            if not data.get("ok"):
                return
            for upd in data.get("result", []):
                self.last_update_id = upd["update_id"]
                msg = upd.get("message") or {}
                if msg.get("date", 0) < self.bot_start_time:
                    continue
                if str(msg.get("chat", {}).get("id")) != str(chat_id):
                    continue
                text = (msg.get("text") or "").strip().lower().lstrip("/")
                if text in ("durum", "status", "rapor"):
                    logger.info("Telegram komut: durum")
                    self.send_status_report()
                elif text in ("yardim", "help", "komutlar"):
                    send_telegram(
                        "<b>Deneme5Bot komutlar</b>\n"
                        "/durum - acik pozisyon + kasa raporu\n"
                        "/yardim - bu liste"
                    )
        except Exception as e:
            logger.debug(f"Telegram komut kontrolu: {e}")

    def send_status_report(self):
        lines = [f"<b>DENEME5 · 30 DK OZET</b> · {tr_now_str('%H:%M')}",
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

        if self.recent_closes:
            kar = sum(1 for c in self.recent_closes if c["pnl_dollar"] > 0)
            zarar = sum(1 for c in self.recent_closes if c["pnl_dollar"] <= 0)
            net = sum(c["pnl_dollar"] for c in self.recent_closes)
            lines.append(
                f"\n<b>KAPANAN (son 30dk)</b> · "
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
            lines.append(f"\n<b>KAPANAN (son 30dk)</b>: yok")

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
                if pos.side == "BUY":
                    stop_dist = (price - pos.stop_price) / price * 100
                else:
                    stop_dist = (pos.stop_price - price) / price * 100
                tag = "+" if pct > 0 else "-"
                lines.append(
                    f"{tag} <a href=\"{url}\">{coin}</a> {side_s} · "
                    f"<b>%{pct:+.2f}</b> · Stop: %{stop_dist:.2f} uzak"
                )
        else:
            lines.append(f"\n<b>ACIK POZISYONLAR</b>: yok")

        send_telegram("\n".join(lines))
        self.recent_closes.clear()
        self.last_report_ts = time.time()

    # -------- loop --------
    def run(self):
        logger.info(
            f"Deneme5Bot baslatildi | {tr_now_iso()} | "
            f"Marjin:${MARGIN_PER_TRADE} x{LEVERAGE} | Loop:{LOOP_SECONDS}s"
        )
        logger.info(f"Kasa: ${self.wallet.total_balance:.2f}")
        send_telegram(
            f"<b>Deneme5Bot v2 BASLATILDI</b>\n"
            f"Strateji: 5m trend + 1m StochRSI (K/D capraz) + yon bazli RVOL\n"
            f"TP: BB > Trailing (%{TRAILING_GIVEBACK_PCT} giveback) > StochRSI (%+{STOCH_REVERSE_MIN_PROFIT}+ iken)\n"
            f"SL: wick + ATR*{ATR_SL_MULT} koruyucu\n"
            f"Filtre: saat blogu {sorted(BLOCKED_HOURS)}, "
            f"RVOL L>={RVOL_MIN_BUY}/S>={RVOL_MIN_SELL}, "
            f"cooldown {SYMBOL_COOLDOWN_MIN}dk/{SYMBOL_COOLDOWN_2LOSS_MIN}dk\n"
            f"Marjin: ${MARGIN_PER_TRADE} x{LEVERAGE} = ${MARGIN_PER_TRADE*LEVERAGE}\n"
            f"Loop: {LOOP_SECONDS}s | Oncelik: {len(PRIORITY_COINS)} coin + benzerleri\n"
            f"Kasa: ${self.wallet.total_balance:.2f}"
        )
        self.refresh_universe()
        while True:
            try:
                if time.time() - self.last_universe_refresh > UNIVERSE_REFRESH_MIN * 60:
                    self.refresh_universe()
                self.manage_positions()
                self.scan()
                self.check_telegram_commands()
                if time.time() - self.last_report_ts >= REPORT_INTERVAL_MIN * 60:
                    try:
                        self.send_status_report()
                    except Exception as e:
                        logger.warning(f"Status rapor hatasi: {e}")
            except KeyboardInterrupt:
                logger.info("Kapatiliyor...")
                break
            except Exception as e:
                logger.error(f"Dongu hatasi: {e}", exc_info=True)
            time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    Deneme5Bot().run()
