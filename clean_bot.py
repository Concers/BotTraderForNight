from __future__ import annotations
"""
CleanBot - Momentum Breakout (Yön 1, temiz sürüm).

Strateji:
  - Evren: market_filter 45M-75M mcap + 24h hacim >= $30M
  - Timeframe: 5m, son 20 kapali mumun breakout'u
  - LONG : kapanis > max(son 20 high) VE hacim >= 1.5x ortalama
  - SHORT: kapanis < min(son 20 low)  VE hacim >= 1.5x ortalama
  - Her mum icin sembol basina 1 kez degerlendirilir (dedupe)

Pozisyon:
  - $100 marjin x 20x = $2000 notional (wallet'tan)
  - Max acik islem: SINIRSIZ
  - Cikis: SADECE %3 trailing stop (TP yok, zaman limiti yok)

DUAL_CONTRARIAN / multi-TF voting / early warning YOK.
"""

import json
import os
import time
import urllib.parse
import urllib.request

from binance_client import BinanceClient
from wallet import Wallet
from logger_setup import setup_logger
from time_utils import tr_now_iso, tr_now_str
import config

logger = setup_logger("CleanBot")

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STATE_FILE = os.path.join(DATA_DIR, "clean_trades.json")
WALLET_FILE = os.path.join(DATA_DIR, "clean_wallet.json")

LOOP_SECONDS = 30
UNIVERSE_REFRESH_MIN = 15
MIN_24H_VOLUME = 30_000_000
BREAKOUT_LOOKBACK = 20
VOLUME_MULTIPLIER = 1.5
TRAILING_PCT = 0.03
MARGIN_PER_TRADE = 100.0
LEVERAGE = 20
REPORT_INTERVAL_MIN = 30


def send_telegram(text: str) -> bool:
    """Clean bot Telegram kanalina (Bot 3) mesaj gonder. Sessiz basarisiz."""
    token = config.TELEGRAM_BOT_TOKEN_3
    chat_id = config.TELEGRAM_CHAT_ID_3
    if not token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception as e:
        logger.warning(f"Telegram gonderilemedi: {e}")
        return False


class Position:
    def __init__(self, symbol: str, side: str, entry_price: float, quantity: float):
        self.symbol = symbol
        self.side = side
        self.entry_price = entry_price
        self.quantity = quantity
        self.entry_time = time.time()
        self.best_price = entry_price
        if side == "BUY":
            self.stop_price = entry_price * (1 - TRAILING_PCT)
        else:
            self.stop_price = entry_price * (1 + TRAILING_PCT)

    def update_trailing(self, current_price: float) -> bool:
        """Trailing stop guncelle. Stop tetiklendiyse True doner."""
        if self.side == "BUY":
            if current_price > self.best_price:
                self.best_price = current_price
                new_stop = self.best_price * (1 - TRAILING_PCT)
                if new_stop > self.stop_price:
                    self.stop_price = new_stop
            return current_price <= self.stop_price
        else:
            if current_price < self.best_price:
                self.best_price = current_price
                new_stop = self.best_price * (1 + TRAILING_PCT)
                if new_stop < self.stop_price:
                    self.stop_price = new_stop
            return current_price >= self.stop_price

    def profit_pct(self, current_price: float) -> float:
        if self.side == "BUY":
            return (current_price - self.entry_price) / self.entry_price * 100
        return (self.entry_price - current_price) / self.entry_price * 100

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol, "side": self.side,
            "entry_price": self.entry_price, "quantity": self.quantity,
            "entry_time": self.entry_time, "best_price": self.best_price,
            "stop_price": self.stop_price,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        p = cls(d["symbol"], d["side"], d["entry_price"], d["quantity"])
        p.entry_time = d.get("entry_time", time.time())
        p.best_price = d.get("best_price", p.entry_price)
        p.stop_price = d.get("stop_price", p.stop_price)
        return p


class CleanBot:
    def __init__(self):
        self.binance = BinanceClient()
        self.wallet = Wallet(wallet_file=WALLET_FILE, initial_balance=1000.0)
        self.positions: dict[str, Position] = {}
        self.universe: list[str] = []
        self.last_universe_refresh = 0.0
        self.last_signal_candle: dict[str, int] = {}
        self.recent_closes: list[dict] = []
        self.last_report_ts = time.time()
        self.last_update_id = 0
        self.bot_start_time = int(time.time())
        self._load_state()

    def _save_state(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        data = {s: p.to_dict() for s, p in self.positions.items()}
        with open(STATE_FILE, "w") as f:
            json.dump(data, f, indent=2)

    def _current_price(self, symbol: str) -> float:
        """Paper trading - her zaman gercek Binance (public) fiyati."""
        try:
            ticker = self.binance.public_client.ticker_price(symbol=symbol)
            return float(ticker["price"])
        except Exception as e:
            logger.debug(f"Fiyat alinamadi ({symbol}): {e}")
            return 0.0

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

    def refresh_universe(self):
        try:
            futures_syms = set(self.binance.get_all_futures_symbols())
            tickers = self.binance.public_client.ticker_24hr_price_change()
            self.universe = sorted(
                t["symbol"] for t in tickers
                if t["symbol"] in futures_syms
                and float(t.get("quoteVolume", 0)) >= MIN_24H_VOLUME
            )
            self.last_universe_refresh = time.time()
            logger.info(
                f"Evren yenilendi: {len(self.universe)} coin "
                f"(USDT perpetual, 24h vol >= ${MIN_24H_VOLUME/1e6:.0f}M)"
            )
        except Exception as e:
            logger.error(f"Evren yenilenemedi: {e}")

    def check_signal(self, symbol: str):
        """Son kapali 5m mumda breakout var mi? (BUY/SELL/None, price, debug)"""
        df = self.binance.get_klines(symbol, "5m", limit=BREAKOUT_LOOKBACK + 5)
        if df.empty or len(df) < BREAKOUT_LOOKBACK + 2:
            return None, 0.0, {}

        # df.iloc[-1] form oluyor olabilir — son kapali: iloc[-2]
        last_closed = df.iloc[-2]
        prev_20 = df.iloc[-(BREAKOUT_LOOKBACK + 2):-2]

        candle_ts = int(last_closed["open_time"].timestamp())
        if self.last_signal_candle.get(symbol) == candle_ts:
            return None, 0.0, {}
        self.last_signal_candle[symbol] = candle_ts

        close = float(last_closed["close"])
        volume = float(last_closed["volume"])
        prev_high = float(prev_20["high"].max())
        prev_low = float(prev_20["low"].min())
        avg_vol = float(prev_20["volume"].mean())
        if avg_vol <= 0:
            return None, 0.0, {}

        vol_ratio = volume / avg_vol
        volume_ok = vol_ratio >= VOLUME_MULTIPLIER
        dbg = {
            "close": close, "prev_high": prev_high, "prev_low": prev_low,
            "vol_ratio": vol_ratio,
        }

        if close > prev_high and volume_ok:
            return "BUY", close, dbg
        if close < prev_low and volume_ok:
            return "SELL", close, dbg
        return None, 0.0, dbg

    def open_position(self, symbol: str, side: str, price: float):
        if symbol in self.positions:
            return
        if not self.wallet.can_open_trade():
            return
        quantity = (MARGIN_PER_TRADE * LEVERAGE) / price
        pos = Position(symbol, side, price, quantity)
        if not self.wallet.open_trade(symbol, side, price):
            return
        self.positions[symbol] = pos
        self._save_state()
        logger.info(
            f"ACILDI: {symbol} {side} @ {price:.6f} | qty:{quantity:.4f} | "
            f"stop:{pos.stop_price:.6f} (%{TRAILING_PCT*100:.1f} trailing)"
        )
        arrow = "LONG" if side == "BUY" else "SHORT"
        url = f"https://www.binance.com/en/futures/{symbol}"
        send_telegram(
            f"<b>ACILDI {arrow}</b> <a href=\"{url}\"><b>{symbol}</b></a>\n"
            f"Giris: <code>{price:.6f}</code>\n"
            f"Miktar: {quantity:.4f}\n"
            f"Stop: <code>{pos.stop_price:.6f}</code> (%{TRAILING_PCT*100:.1f} trailing)\n"
            f"Kasa: ${self.wallet.available_balance:.2f} / ${self.wallet.total_balance:.2f}"
        )

    def manage_positions(self):
        pnl_log = []
        for symbol, pos in list(self.positions.items()):
            price = self._current_price(symbol)
            if price <= 0:
                continue
            pnl_log.append(f"{symbol}:%{pos.profit_pct(price):+.1f}")
            if pos.update_trailing(price):
                pnl_pct = pos.profit_pct(price)
                reason = (
                    f"TRAILING_STOP @ {pos.stop_price:.6f} | Kar %{pnl_pct:+.2f}"
                )
                pnl_dollar = self.wallet.close_trade(
                    symbol, pos.side, pos.entry_price, price, reason
                )
                self.positions.pop(symbol, None)
                self.recent_closes.append({
                    "symbol": symbol, "side": pos.side,
                    "pnl_dollar": pnl_dollar or 0.0, "pnl_pct": pnl_pct,
                })
                logger.info(f"KAPANDI: {symbol} | {reason}")
                emoji = "KAR" if pnl_dollar and pnl_dollar > 0 else "ZARAR"
                url = f"https://www.binance.com/en/futures/{symbol}"
                send_telegram(
                    f"<b>KAPANDI</b> <a href=\"{url}\"><b>{symbol}</b></a> - {emoji}\n"
                    f"Giris: <code>{pos.entry_price:.6f}</code>\n"
                    f"Cikis: <code>{price:.6f}</code>\n"
                    f"PnL: <b>${pnl_dollar:+.2f}</b> (%{pnl_pct:+.2f})\n"
                    f"Kasa: ${self.wallet.total_balance:.2f}"
                )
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
                sig, price, dbg = self.check_signal(symbol)
            except Exception as e:
                logger.debug(f"{symbol} signal hatasi: {e}")
                continue
            if not sig:
                continue
            trigger = dbg["prev_high"] if sig == "BUY" else dbg["prev_low"]
            logger.info(
                f"BREAKOUT {sig}: {symbol} | close:{dbg['close']:.6f} "
                f"trigger:{trigger:.6f} vol x{dbg['vol_ratio']:.2f}"
            )
            self.open_position(symbol, sig, price)

    def check_telegram_commands(self):
        """Telegram'dan gelen komutlari kontrol et (sadece Bot 3 chat)."""
        token = config.TELEGRAM_BOT_TOKEN_3
        chat_id = config.TELEGRAM_CHAT_ID_3
        if not token or not chat_id:
            return
        try:
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            params = urllib.parse.urlencode({
                "offset": self.last_update_id + 1,
                "timeout": 0,
            })
            with urllib.request.urlopen(f"{url}?{params}", timeout=5) as resp:
                data = json.loads(resp.read())
            if not data.get("ok"):
                return
            for upd in data.get("result", []):
                self.last_update_id = upd["update_id"]
                msg = upd.get("message") or {}
                if msg.get("date", 0) < self.bot_start_time:
                    continue  # bot baslamadan onceki mesajlari atla
                if str(msg.get("chat", {}).get("id")) != str(chat_id):
                    continue  # sadece izinli chat
                text = (msg.get("text") or "").strip().lower().lstrip("/")
                if text in ("durum", "status", "rapor"):
                    logger.info("Telegram komut: durum")
                    self.send_status_report()
                elif text in ("yardim", "help", "komutlar"):
                    send_telegram(
                        "<b>CleanBot komutlar</b>\n"
                        "/durum - acik pozisyon + kasa raporu\n"
                        "/yardim - bu liste"
                    )
        except Exception as e:
            logger.debug(f"Telegram komut kontrolu: {e}")

    def send_status_report(self):
        """30dk ozet: kasa + son 30dk kapananlar + acik pozisyonlar."""
        lines = [f"<b>📊 30 DK ÖZET</b> · {tr_now_str('%H:%M')}",
                 "━━━━━━━━━━━━━━━━━━"]

        w = self.wallet.data
        total_pnl_pct = (
            (w["balance"] - w["initial_balance"]) / w["initial_balance"] * 100
            if w["initial_balance"] else 0
        )
        lines.append(
            f"\n💰 <b>KASA</b>\n"
            f"Bakiye: <b>${w['balance']:.2f}</b> "
            f"(${w['total_pnl']:+.2f} · %{total_pnl_pct:+.1f})\n"
            f"Kullanilabilir: ${self.wallet.available_balance:.2f} "
            f"(Reserved: ${w['reserved']:.2f})\n"
            f"Toplam islem: {w['total_trades']} · "
            f"✅{w['wins']} ❌{w['losses']}"
        )

        if self.recent_closes:
            kar_adet = sum(1 for c in self.recent_closes if c["pnl_dollar"] > 0)
            zarar_adet = sum(1 for c in self.recent_closes if c["pnl_dollar"] <= 0)
            net = sum(c["pnl_dollar"] for c in self.recent_closes)
            lines.append(
                f"\n📕 <b>KAPANAN (son 30dk)</b> · "
                f"{len(self.recent_closes)} islem · ✅{kar_adet} ❌{zarar_adet} · "
                f"Net <b>${net:+.2f}</b>"
            )
            for c in self.recent_closes[-15:]:
                coin = c["symbol"].replace("USDT", "")
                url = f"https://www.binance.com/en/futures/{c['symbol']}"
                side_s = "L" if c["side"] == "BUY" else "S"
                emoji = "✅" if c["pnl_dollar"] > 0 else "❌"
                lines.append(
                    f"{emoji} <a href=\"{url}\">{coin}</a> {side_s} · "
                    f"<b>${c['pnl_dollar']:+.2f}</b> (%{c['pnl_pct']:+.2f})"
                )
        else:
            lines.append(f"\n📕 <b>KAPANAN (son 30dk)</b>: yok")

        if self.positions:
            lines.append(
                f"\n📗 <b>ACIK POZISYONLAR</b> ({len(self.positions)})"
            )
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
                emoji = "🟢" if pct > 0 else "🔴"
                lines.append(
                    f"{emoji} <a href=\"{url}\">{coin}</a> {side_s} · "
                    f"<b>%{pct:+.2f}</b> · Stop: %{stop_dist:.2f} uzak"
                )
        else:
            lines.append(f"\n📗 <b>ACIK POZISYONLAR</b>: yok")

        send_telegram("\n".join(lines))
        self.recent_closes.clear()
        self.last_report_ts = time.time()

    def run(self):
        logger.info(
            f"CleanBot baslatildi | {tr_now_iso()} | "
            f"Marjin:${MARGIN_PER_TRADE} x{LEVERAGE} | "
            f"Trailing:%{TRAILING_PCT*100:.1f} | Loop:{LOOP_SECONDS}s"
        )
        logger.info(f"Kasa: ${self.wallet.total_balance:.2f}")
        send_telegram(
            f"<b>CleanBot BASLATILDI</b>\n"
            f"Strateji: Momentum Breakout 5m\n"
            f"Marjin: ${MARGIN_PER_TRADE} x{LEVERAGE} = ${MARGIN_PER_TRADE*LEVERAGE}\n"
            f"Trailing: %{TRAILING_PCT*100:.1f} | Loop: {LOOP_SECONDS}s\n"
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
    CleanBot().run()
