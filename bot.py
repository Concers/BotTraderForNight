#!/usr/bin/env python3
from __future__ import annotations
"""
BotTraderForNight - Ana Bot Dongusu
====================================
1) CMC'den 45M-75M market cap coinleri ceker
2) Binance Futures'ta 3dk ve 5dk mumlari analiz eder
3) CANSLIM skorlar, uygun olanlarda islem acar
4) Telegram'a detayli rapor gonderir
5) Pozisyon takibi (breakeven, time-stop)
"""

import asyncio
import time
from datetime import datetime, timedelta
import pandas as pd
from time_utils import tr_now, parse_iso_tr, TR_TZ
from logger_setup import setup_logger
from binance_client import BinanceClient
from telegram_bot import TelegramNotifier, TelegramSignalReceiver
from indicators import run_all_indicators
from scoring import CANSLIMScorer
from risk_manager import RiskManager
from market_filter import MarketCapFilter
from trade_journal import TradeJournal, CoinLists
from report_generator import generate_pdf_report
from wallet import Wallet
from market_scanner import MarketScanner
from trading_rules import TradingRules
import config

logger = setup_logger("Bot")

# === v2 Giris Kalitesi Filtreleri (21.04.2026 analizi sonrasi) ===
# 21 Nisan: -$700 gunu. 09:00 saatinde tek basina -$742. Gece saatleri kayipli.
# ARIAUSDT/GIGGLEUSDT gibi coinlere 3-4 kez tekrar tekrar girilip hep kaybedilmis.
# GAP_KORUMA 8 kez = -$917 toplam. Giris kalitesi zayif.

# Saat blogu: 21.04.2026 analizi sonrasi
#   - Gece/erken sabah (23-06:59): likidite dusuk
#   - 09:00 TR: NYSE acilisi — 21 Nisan'da tek basina -$742 kayip (10 trade / 1 kazanc)
#   - 12:00 TR: Ogle konsolidasyonu kirilma — 21 Nisan -$218 (5 trade / 0 kazanc)
BLOCKED_HOURS_TR = {9, 12, 23, 0, 1, 2, 3, 4, 5, 6}
# Coin cooldown (in-memory): kaybeden sembole tekrar giris oncesi bekleme
SYMBOL_COOLDOWN_MIN = 45
SYMBOL_COOLDOWN_2LOSS_MIN = 180
# Siki giris: volatilite ve hacim tabani
# 22.04.2026 kalibrasyonu: onceki %0.3 / 1.3 esikleri cok sert -> 25/25 sinyal
# reddedildi. Binance'in LIVE mumu yarim hacim dondurdugu icin RVOL artificially
# dusuyordu. Son KAPALI mum (iloc[-2]) uzerinden hesapla + esigi 1.0'a indir.
STRICT_ATR_PCT_MIN = 0.002  # ATR(14)/price >= %0.2 (squeeze engel)
STRICT_RVOL_MIN = 1.0       # relative volume son 20 mum ort'a gore
# v2 Gap koruma: volatilite patlamasi + stop mesafe sanity
# 21 Nisan: GAP_KORUMA 8 kez = -$917 toplam. En kotu: -$259 (%-13).
GAP_BURST_MULT = 2.0        # son 1m mum range > 2x ATR(14) ise giris yok
GAP_STOP_DIST_MIN = 0.003   # stop %0.3'ten yakinsa hemen yenir, girme
GAP_STOP_DIST_MAX = 0.04    # stop %4'ten uzaksa tek kayip cok buyuk, girme


class TradingBot:
    """Ana trading bot."""

    def __init__(self):
        logger.info("=" * 50)
        logger.info("BotTraderForNight baslatiliyor...")
        logger.info("=" * 50)

        self.binance = BinanceClient()
        self.notifier = TelegramNotifier()
        self.scorer = CANSLIMScorer()
        self.risk = RiskManager()
        self.market_filter = MarketCapFilter(self.binance)
        self.journal = TradeJournal()
        self.coin_lists = CoinLists()
        self.wallet = Wallet()
        self.scanner = MarketScanner(self.binance)
        self.rules = TradingRules()
        self._monitoring = True
        self._futures_symbols = set()
        # v2: in-memory cooldown takibi (kalici blacklist trade_journal/coin_lists'te)
        self._symbol_cooldown_until: dict[str, float] = {}
        self._symbol_consec_losses: dict[str, int] = {}

    @staticmethod
    def _trade_risk_and_r(trade: dict) -> tuple[float, float, float]:
        """Bir journal trade'inden (risk_usd, pnl_usd, r_multiple) hesapla.

        R = pnl / |entry - stop| * quantity. risk<=0 ise (0,0,0) doner.
        Acik (kapanmamis) trade icin pnl=0, r=0 olur; ama risk_usd hesaplanir.
        """
        try:
            entry = float(trade.get("entry_price") or 0)
            stop = float(trade.get("stop_price") or 0)
            qty = float(trade.get("quantity") or 0)
            risk = abs(entry - stop) * qty
            pnl = float(trade.get("pnl") or 0)
            r = (pnl / risk) if risk > 0 else 0.0
            return risk, pnl, r
        except (TypeError, ValueError):
            return 0.0, 0.0, 0.0

    def _register_close_result(self, symbol: str, pnl: float) -> None:
        """v2: Kapanis sonrasi coin cooldown guncelle.

        - Kayip -> cooldown (art arda sayisi arttikca sure uzar)
        - Kar -> art arda kayip sayacini sifirla
        """
        try:
            if pnl is None:
                return
            if pnl <= 0:
                losses = self._symbol_consec_losses.get(symbol, 0) + 1
                self._symbol_consec_losses[symbol] = losses
                mins = SYMBOL_COOLDOWN_2LOSS_MIN if losses >= 2 else SYMBOL_COOLDOWN_MIN
                self._symbol_cooldown_until[symbol] = time.time() + mins * 60
                logger.info(
                    f"COOLDOWN: {symbol} {mins}dk "
                    f"({losses}. art arda kayip, pnl=${pnl:.2f})"
                )
            else:
                if self._symbol_consec_losses.get(symbol, 0) > 0:
                    logger.info(f"COOLDOWN sayaci sifirlandi: {symbol} (kar ${pnl:.2f})")
                self._symbol_consec_losses[symbol] = 0
        except Exception as e:
            logger.debug(f"_register_close_result hatasi ({symbol}): {e}")

    async def recover_open_positions(self):
        """
        Bot acildiginda Binance'teki acik pozisyonlari kontrol et.
        Varsa risk manager'a kaydet ve Telegram'a rapor gonder.
        """
        logger.info("Acik pozisyonlar kontrol ediliyor...")
        positions = self.binance.get_open_positions()

        if not positions:
            logger.info("Acik pozisyon yok.")
            await self.notifier.send_message("🔄 Bot yeniden basladi. Acik pozisyon yok.")
            return

        msg_lines = ["🔄 <b>BOT YENIDEN BASLADI</b>\n━━━━━━━━━━━━━━━━━━"]

        for pos in positions:
            symbol = pos["symbol"]
            side = pos["side"]
            entry = pos["entry_price"]
            mark = pos["mark_price"]
            pnl = pos["unrealized_pnl"]
            qty = pos["quantity"]

            # Adaptive stop hesapla
            df = self.binance.get_klines(symbol, interval="3m", limit=200)
            if not df.empty:
                df = run_all_indicators(df)
                stop_info = self.risk.get_adaptive_stop_loss(df, entry, side)
                stop_price = stop_info["stop_price"]
                time_limit = stop_info["time_limit_min"]
            else:
                # Veri yoksa basit stop (%2)
                stop_price = entry * 0.98 if side == "BUY" else entry * 1.02
                time_limit = 30

            # Risk manager'a kaydet
            trade = self.risk.register_trade(
                symbol=symbol, side=side, entry_price=entry,
                stop_price=stop_price, quantity=qty,
                time_limit_min=time_limit,
            )
            # Time-stop'u sifirla (ne zaman acildigini bilmiyoruz, 30dk ver)
            trade.entry_time = time.time()

            # Kar durumuna gore T1/T2 flag'lerini ayarla
            profit_pct = trade.current_profit_pct(mark)
            if profit_pct >= 2.0:
                trade.breakeven_hit = True
                trade.stop_price = entry * 1.003 if side == "BUY" else entry * 0.997
            if profit_pct >= 4.0:
                trade.t2_hit = True
                trade.stop_price = entry * 1.015 if side == "BUY" else entry * 0.985

            emoji = "🟢" if pnl >= 0 else "🔴"
            msg_lines.append(
                f"\n{emoji} <b>{symbol} {'LONG' if side == 'BUY' else 'SHORT'}</b>\n"
                f"   Giris: {entry} | Simdi: {mark}\n"
                f"   PnL: <b>${pnl:+.2f}</b> (%{profit_pct:+.2f})\n"
                f"   Miktar: {qty} | Stop: {stop_price:.6f}"
            )

        msg_lines.append(f"\n━━━━━━━━━━━━━━━━━━\n📂 Toplam: {len(positions)} acik pozisyon")
        await self.notifier.send_message("\n".join(msg_lines))
        logger.info(f"{len(positions)} acik pozisyon yuklendi.")

    def _build_pretrade_analysis(
        self, *, symbol, side, entry, score, setup, stop_info, quantity,
        rsi_1m, rsi_5m, slope_1m, df, coin_profile, btc_df, mood,
    ) -> str:
        """Pozisyon acilmadan once Telegram'a gonderilen detayli analiz."""
        from datetime import datetime, timezone, timedelta

        TR_TZ = timezone(timedelta(hours=3))
        now_tr = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M TR")
        side_tr = "LONG" if side == "BUY" else "SHORT"
        emoji_side = "📈" if side == "BUY" else "📉"

        # --- Fiyat seviyeleri ---
        stop = stop_info["stop_price"]
        stop_dist_pct = stop_info.get("stop_distance_pct", 0)
        atr_val = float(df["atr"].iloc[-1]) if "atr" in df.columns else 0.0
        if side == "BUY":
            t1 = entry * 1.02
            t2 = entry * 1.04
            t1_stop = entry * 1.003
            t2_stop = entry * 1.015
            resistance_50 = float(df["high"].tail(50).max())
            reward_abs = resistance_50 - entry
        else:
            t1 = entry * 0.98
            t2 = entry * 0.96
            t1_stop = entry * 0.997
            t2_stop = entry * 0.985
            support_50 = float(df["low"].tail(50).min())
            reward_abs = entry - support_50
        stop_abs = abs(entry - stop)
        rr = reward_abs / stop_abs if stop_abs > 0 else 0

        # --- PnL tahmini (20x kaldirac, mevcut marjin) ---
        MARGIN = 20.0
        LEVERAGE = 20
        notional = MARGIN * LEVERAGE
        risk_usd = (stop_abs / entry) * notional
        target_usd = (reward_abs / entry) * notional

        # --- Skor bileşenleri ---
        comps = score.get("components", {}) if isinstance(score, dict) else {}
        final_score = score.get("score", 0) if isinstance(score, dict) else 0
        # Scanner profili
        scanner_score = 0
        scanner_cat = "?"
        rvol = rs = 0.0
        funding = 0.0
        rsi_3m_val = float(df["rsi"].iloc[-1]) if "rsi" in df.columns else 0.0
        slope_3m_val = 0.0
        if coin_profile is not None:
            scanner_score = (getattr(coin_profile, "long_score", 0) if side == "BUY"
                             else getattr(coin_profile, "short_score", 0))
            scanner_cat = getattr(coin_profile, "category", "?")
            rvol = getattr(coin_profile, "rvol", 0.0) or 0.0
            rs = getattr(coin_profile, "rs_vs_btc", 0.0) or 0.0
            funding = getattr(coin_profile, "funding_rate", 0.0) or 0.0
            slope_3m_val = getattr(coin_profile, "rsi_slope_3m", 0.0) or 0.0

        # --- Contrarian flag ---
        contrarian = (
            (side == "BUY" and funding < -0.001) or
            (side == "SELL" and funding > 0.001)
        )

        # --- BTC / piyasa ---
        btc_sentiment = getattr(self.scanner, "btc_sentiment", "NOTR")
        btc_perf_1h = getattr(self.scanner, "btc_perf_1h", 0.0) or 0.0
        btc_perf_24h = getattr(self.scanner, "btc_perf_24h", 0.0) or 0.0
        btc_funding = getattr(self.scanner, "btc_funding", 0.0) or 0.0

        # --- Gecmis benzer islemler ---
        hist = self.journal.get_similar_trades(symbol, side, days=30)

        # --- RSI gosterim ---
        rsi_1m_s = f"{rsi_1m:.0f}" if rsi_1m is not None else "N/A"
        rsi_5m_s = f"{rsi_5m:.0f}" if rsi_5m is not None else "N/A"

        # --- Filtre gecis ozet ---
        checks = []
        if scanner_score >= 70:
            checks.append(f"✓ Scanner skor {scanner_score}")
        elif scanner_score >= 65:
            checks.append(f"⚠️ Scanner skor {scanner_score} (sinir)")
        if final_score >= 70:
            checks.append(f"✓ CANSLIM {final_score}")
        else:
            checks.append(f"⚠️ CANSLIM {final_score}")
        if rvol >= 1.5:
            checks.append(f"✓ RVOL {rvol:.2f}")
        else:
            checks.append(f"⚠️ RVOL {rvol:.2f} (dusuk hacim)")
        if rr >= 2.0:
            checks.append(f"✓ RR {rr:.2f}")
        elif rr >= 1.3:
            checks.append(f"⚠️ RR {rr:.2f} (orta)")
        else:
            checks.append(f"⚠️ RR {rr:.2f} (zayif reward)")
        if contrarian:
            checks.append(f"🎯 Contrarian funding {funding*100:+.3f}%")

        lines = [
            f"🧪 <b>PRE-TRADE ANALIZ</b>",
            f"━━━━━━━━━━━━━━━━━━",
            f"{emoji_side} <b>{symbol} {side_tr}</b> @ ${entry:.6f}",
            f"⏰ {now_tr}",
            f"",
            f"📊 <b>SKOR</b>",
            f"  Scanner {'LongS' if side=='BUY' else 'ShortS'}: <b>{scanner_score}</b> "
            f"({scanner_cat})",
            f"  CANSLIM Final: <b>{final_score}</b> /100",
        ]
        if comps:
            lines.append(
                f"    C:{comps.get('C',0)} A:{comps.get('A',0)} "
                f"V:{comps.get('V',0)} S:{comps.get('S',0)} "
                f"L:{comps.get('L',0)} M:{comps.get('M',0)} "
                f"T:{comps.get('T',0)}"
            )

        lines += [
            f"",
            f"📉 <b>TEKNIK</b>",
            f"  RSI 1m:{rsi_1m_s} (slope {slope_1m:+.1f})",
            f"  RSI 3m:{rsi_3m_val:.0f} (slope {slope_3m_val:+.1f})",
            f"  RSI 5m:{rsi_5m_s}",
            f"  RVOL: <b>{rvol:.2f}x</b>  RS vs BTC: {rs:+.1f}",
            f"  Funding: %{funding*100:+.3f}"
            + ("  ⚡contrarian" if contrarian else ""),
            f"",
            f"📏 <b>POZISYON</b>",
            f"  Giris:  ${entry:.6f}",
            f"  Stop:   ${stop:.6f}  (mesafe %{stop_dist_pct})",
            f"  T1 ±2%: ${t1:.6f} → stop ${t1_stop:.6f} (breakeven)",
            f"  T2 ±4%: ${t2:.6f} → stop ${t2_stop:.6f} (kar kilidi)",
            f"  Marjin: ${MARGIN:.0f} × {LEVERAGE}x = ${notional:.0f} notional",
            f"  Risk:   <b>-${risk_usd:.2f}</b>  Hedef: <b>+${target_usd:.2f}</b>",
            f"  RR: <b>{rr:.2f}</b>  ATR: {atr_val:.6f}",
            f"",
            f"🌐 <b>BTC / PIYASA</b>",
            f"  Sentiment: {btc_sentiment}  Mood: {mood}",
            f"  BTC 1s: %{btc_perf_1h:+.2f}  24s: %{btc_perf_24h:+.2f}",
            f"  BTC Funding: %{btc_funding*100:+.4f}",
            f"",
            f"📜 <b>GECMIS (30g {symbol} {side_tr})</b>",
        ]
        if hist.get("count", 0) == 0:
            lines.append("  Kayit yok (yeni coin/yön).")
        else:
            lines.append(
                f"  {hist['count']} islem | WR %{hist['win_rate']} "
                f"({hist['wins']}W/{hist['losses']}L)"
            )
            lines.append(
                f"  Ort PnL: ${hist['avg_pnl_usd']:+.2f} "
                f"(%{hist['avg_pnl_pct']:+.2f})"
            )

        lines += [
            f"",
            f"✅ <b>FILTRE GECISI</b>",
        ]
        lines.extend(f"  {c}" for c in checks)
        lines.append(f"━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    def _build_pretrade_data(self, *, symbol, side, entry, score, stop_info,
                              quantity, rsi_1m, rsi_5m, slope_1m, df,
                              coin_profile, mood):
        """Pre-trade analiz raporu icin tum veriyi tek dict'te topla."""
        stop = stop_info["stop_price"]
        stop_dist_pct = abs(entry - stop) / entry * 100
        notional = quantity * entry
        # Marjin varsayimi: 20x kaldirac
        leverage = 20
        margin = notional / leverage
        risk_usd = abs(entry - stop) * quantity

        # T1 %2, T2 %4 (risk_manager mantigi)
        if side == "BUY":
            t1 = entry * 1.02
            t2 = entry * 1.04
        else:
            t1 = entry * 0.98
            t2 = entry * 0.96
        target1_usd = abs(t1 - entry) * quantity
        target2_usd = abs(t2 - entry) * quantity

        # RR hesabi (stop'a karsi T2 hedefi)
        rr = target2_usd / risk_usd if risk_usd > 0 else 0

        # RSI 3m (ana df)
        rsi_3m = float(df["rsi"].iloc[-1]) if "rsi" in df.columns else 0.0

        # Scanner'dan zenginlestirmeler
        rvol = getattr(coin_profile, "rvol", 0.0) if coin_profile else 0.0
        rs_btc = getattr(coin_profile, "rs_btc", 0.0) if coin_profile else 0.0
        funding = (getattr(coin_profile, "funding_rate", 0.0)
                   if coin_profile else 0.0) or 0.0
        scanner_score = (getattr(coin_profile, "long_score", 0)
                         if side == "BUY"
                         else getattr(coin_profile, "short_score", 0)) \
            if coin_profile else 0

        # Contrarian flag: funding yonu ile yon ayni contrarian ise
        contrarian = (scanner_score >= 70 and (
            (side == "BUY" and funding < 0) or
            (side == "SELL" and funding > 0)
        ))

        # Filtreler (bu noktada hepsi gectigi icin pass/margin)
        filters = [
            ("Scanner skor", "pass",
             f"{scanner_score} (>= 70 guclu)" if scanner_score >= 70
             else f"{scanner_score} (65-69 zayif)"),
            ("CANSLIM", "pass" if score.get("score", 0) >= 60 else "margin",
             f"{score.get('score', 0)}/100 [{score.get('decision', '-')}]"),
            ("RVOL", "pass" if rvol >= 1.5 else "margin",
             f"{rvol:.2f}" + (" (esik alti)" if rvol < 1.5 else "")),
            ("Funding", "pass" if abs(funding) <= 0.0015 else "margin",
             f"%{funding*100:+.4f}" +
             (" contrarian" if contrarian else
              (" (yuksek)" if abs(funding) > 0.0015 else ""))),
            ("RSI slope 1m", "pass" if abs(slope_1m or 0) <= 2 else "margin",
             f"{slope_1m:+.1f}" if slope_1m is not None else "-"),
            ("Market mood", "info", str(mood)),
        ]

        # Benzer gecmis islem
        similar = self.journal.get_similar_trades(symbol, side, days=30)

        # BTC durumu
        btc_sentiment = getattr(self.scanner, "btc_sentiment", "?") \
            if self.scanner else "?"
        btc_perf_1h = getattr(self.scanner, "btc_perf_1h", 0.0) \
            if self.scanner else 0.0

        return {
            "symbol": symbol, "side": side, "entry": float(entry),
            "quantity": float(quantity), "notional": float(notional),
            "margin": float(margin),
            "scanner_score": int(scanner_score),
            "canslim_score": int(score.get("score", 0)),
            "canslim_components": score.get("components", {}),
            "rsi_3m": rsi_3m,
            "rsi_5m": float(rsi_5m or 0),
            "rsi_1m": float(rsi_1m or 0),
            "slope_1m": float(slope_1m or 0),
            "rvol": float(rvol), "rs_btc": float(rs_btc),
            "funding": float(funding),
            "stop": float(stop), "t1": float(t1), "t2": float(t2),
            "stop_dist_pct": stop_dist_pct,
            "t1_pct": 2.0, "t2_pct": 4.0,
            "risk_usd": risk_usd,
            "target1_usd": target1_usd, "target2_usd": target2_usd,
            "rr": rr, "rr_label": "T2 (%4) / Stop",
            "filters": filters, "similar": similar,
            "btc_sentiment": btc_sentiment, "btc_mood": mood,
            "btc_perf_1h": btc_perf_1h,
            "contrarian": contrarian,
        }

    async def process_signal(self, side: str, symbol: str, coin_profile=None):
        """
        Ana sinyal isleme pipeline'i.
        Sequential Processing: Receipt -> Analysis -> Synthesis -> Execution -> Monitoring

        coin_profile: SHORT icin scanner'dan gelen CoinProfile (CANSLIM atlanir).
        """
        logger.info(f"{'='*40}")
        logger.info(f"SINYAL ISLENIYOR: {side} {symbol}")
        logger.info(f"{'='*40}")

        # --- 1. HIZLI FILTRELER ---

        # Vadeli islemde var mi?
        if self._futures_symbols and symbol not in self._futures_symbols:
            logger.warning(f"{symbol} vadeli islemlerde yok. Atlanacak.")
            return

        # NO-TRADE ZONE kontrolu (TR saat bazli)
        in_zone, event_name = self.rules.is_no_trade_zone()
        if in_zone:
            logger.warning(
                f"{symbol} NO-TRADE ZONE: {event_name}. Atlanacak."
            )
            return

        # v2: Saat blogu (TR) - gece/erken sabah likidite dusuk
        if tr_now().hour in BLOCKED_HOURS_TR:
            logger.info(
                f"{symbol} SAAT BLOGU: TR {tr_now().hour:02d}:xx "
                f"(bloklu saatler {sorted(BLOCKED_HOURS_TR)}). Atlanacak."
            )
            return

        # v2: Coin cooldown - kaybeden sembole hemen geri donme
        cd_until = self._symbol_cooldown_until.get(symbol, 0.0)
        if cd_until > time.time():
            kalan = int((cd_until - time.time()) / 60)
            logger.info(f"{symbol} COOLDOWN ({kalan}dk kaldi). Atlanacak.")
            return

        # --- DUAL CONTRARIAN: scanner yonu + funding yorumu eslesirse
        # diger filtreleri by-pass et. (side=BUY + fr<0) veya (side=SELL + fr>0)
        profile_fr = 0.0
        if coin_profile is not None:
            profile_fr = getattr(coin_profile, "funding_rate", 0.0) or 0.0
        dual_contrarian = (
            (side == "BUY" and profile_fr < 0) or
            (side == "SELL" and profile_fr > 0)
        )
        if dual_contrarian:
            logger.info(
                f"{symbol} DUAL CONTRARIAN: scanner {side} + funding "
                f"%{profile_fr*100:+.4f} ayni yon -> yumusak filtreler"
            )

        # Funding hard filter DEVRE DISI - contrarian firsatlari kaciyorduk.
        # Bilgi amacli log'lanir ama bloklanmaz.
        try:
            fr = self.binance.get_funding_rate(symbol)
            if self.rules.is_funding_blocked(fr):
                logger.info(
                    f"{symbol} funding asiri: %{fr*100:+.4f} (bilgi; filter kapali)"
                )
        except Exception as e:
            logger.debug(f"Funding kontrolu atlandi ({symbol}): {e}")

        # Testnet'te gecerli mi?
        if not self.binance.is_tradeable(symbol):
            logger.warning(f"{symbol} testnet'te yok. Atlanacak.")
            return

        # Blacklist kontrolu
        if self.coin_lists.is_blacklisted(symbol):
            logger.info(f"{symbol} blacklist'te. Atlanacak.")
            return

        # Max acik islem kontrolu
        if not self.risk.can_open_trade():
            return

        # Kasa kontrolu ($20 marjin var mi?)
        if not self.wallet.can_open_trade():
            logger.warning(f"Kasa yetersiz: ${self.wallet.available_balance:.2f}")
            return

        # Ayni coinde acik islem var mi?
        if symbol in self.risk.active_trades:
            logger.warning(f"{symbol} icin zaten acik islem var. Atlanacak.")
            return

        # Market cap filtresi kaldirildi - tum coinler taranacak

        # --- 2. VERI AL ve INDIKATOR HESAPLA ---
        df = self.binance.get_klines(symbol, interval="3m", limit=200)
        if df.empty:
            logger.error(f"{symbol} icin veri alinamadi.")
            return

        df = run_all_indicators(df)

        # --- PRE-ENTRY: Multi-TF RSI divergence + slope kontrolu ---
        # 5m RSI vs 1m RSI farki > 15 = momentum kaybi (sahte pump)
        # 1m RSI slope < 0 (LONG icin) veya > 0 (SHORT icin) = yorgun giris
        # DUAL CONTRARIAN aktifse bu kontroller bilgi amaçlı, iptal etmez.
        rsi_1m = rsi_5m = None
        slope_1m = 0.0
        try:
            from indicators import rsi_slope
            df_5m = self.binance.get_klines(symbol, interval="5m", limit=50)
            df_1m = self.binance.get_klines(symbol, interval="1m", limit=50)
            if not df_5m.empty and not df_1m.empty:
                df_5m = run_all_indicators(df_5m)
                df_1m = run_all_indicators(df_1m)
                rsi_5m = float(df_5m["rsi"].iloc[-1])
                rsi_1m = float(df_1m["rsi"].iloc[-1])
                slope_1m = rsi_slope(df_1m, 3)

                if dual_contrarian:
                    # Sadece bilgi logu
                    logger.info(
                        f"{symbol} RSI bilgi: 1m:{rsi_1m:.0f} 5m:{rsi_5m:.0f} "
                        f"slope1m:{slope_1m:+.1f} [contrarian override]"
                    )
                elif side == "BUY":
                    # LONG icin: 5m guclu ama 1m cok dusukse = fake pump
                    if rsi_5m - rsi_1m > 15:
                        logger.warning(
                            f"{symbol} MOMENTUM DIVERGENCE: 5m:{rsi_5m:.0f} vs "
                            f"1m:{rsi_1m:.0f} (fark {rsi_5m-rsi_1m:.0f}). LONG iptal."
                        )
                        self.journal.record_rejected(
                            symbol, {"score": 0, "components": {}},
                            f"DIVERGENCE: 5m-1m RSI fark {rsi_5m-rsi_1m:.0f}"
                        )
                        return
                    # 1m RSI slope negatifse = giris yorgun
                    if slope_1m < -2:
                        logger.warning(
                            f"{symbol} RSI SLOPE ZAYIF: 1m slope:{slope_1m:.1f}. "
                            f"LONG iptal."
                        )
                        self.journal.record_rejected(
                            symbol, {"score": 0, "components": {}},
                            f"1m RSI slope {slope_1m:.1f} negatif"
                        )
                        return
                else:  # SELL
                    # SHORT icin ters: 5m dusuk ama 1m yuksekse = bounce riski
                    if rsi_1m - rsi_5m > 15:
                        logger.warning(
                            f"{symbol} MOMENTUM DIVERGENCE: 5m:{rsi_5m:.0f} vs "
                            f"1m:{rsi_1m:.0f} (bounce riski). SHORT iptal."
                        )
                        self.journal.record_rejected(
                            symbol, {"score": 0, "components": {}},
                            f"DIVERGENCE: 1m-5m RSI fark {rsi_1m-rsi_5m:.0f}"
                        )
                        return
                    if slope_1m > 2:
                        logger.warning(
                            f"{symbol} RSI SLOPE POZITIF: 1m slope:{slope_1m:.1f} "
                            f"(bounce). SHORT iptal."
                        )
                        self.journal.record_rejected(
                            symbol, {"score": 0, "components": {}},
                            f"1m RSI slope {slope_1m:.1f} pozitif (SHORT'a ters)"
                        )
                        return
        except Exception as e:
            logger.debug(f"Multi-TF RSI kontrolu atlandi ({symbol}): {e}")

        # --- PRE-ENTRY: FOMO / Pullback Filtresi ---
        # Triple sart (hepsi true ise FOMO -> iptal):
        #   1. Son 3 mum range avg 20mum avg'dan 2.5x +
        #   2. Son mum extension (LONG: close > prev_high; SHORT: close < prev_low)
        #   3. Wick minimal (LONG: upper_wick/body < 0.3; SHORT: lower_wick/body < 0.3)
        # DUAL CONTRARIAN aktifse FOMO filter devre disi (ters yonlu pozisyon alinir).
        try:
            last3 = df.tail(3)
            ranges = (last3["high"] - last3["low"]).values
            avg_range_20 = float((df["high"] - df["low"]).tail(20).mean())
            last_candle = df.iloc[-1]
            prev_candle = df.iloc[-2]

            body = abs(float(last_candle["close"]) - float(last_candle["open"]))

            if side == "BUY":
                is_extension = float(last_candle["close"]) > float(prev_candle["high"])
                upper_wick = float(last_candle["high"]) - max(
                    float(last_candle["close"]), float(last_candle["open"])
                )
                wick_ratio = upper_wick / (body + 1e-9)
                wick_dir = "ust"
            else:
                is_extension = float(last_candle["close"]) < float(prev_candle["low"])
                lower_wick = min(
                    float(last_candle["close"]), float(last_candle["open"])
                ) - float(last_candle["low"])
                wick_ratio = lower_wick / (body + 1e-9)
                wick_dir = "alt"

            if avg_range_20 > 0 and ranges.mean() > avg_range_20 * 2.5:
                if (ranges[-1] > avg_range_20 * 2.0
                        and is_extension
                        and wick_ratio < 0.3):
                    if dual_contrarian:
                        logger.info(
                            f"{symbol} FOMO tespit edildi ama contrarian override: "
                            f"{wick_dir} wick ratio:{wick_ratio:.2f}"
                        )
                    else:
                        logger.warning(
                            f"{symbol} FOMO ENTRY: range avg %{ranges.mean()/avg_range_20:.1f}x "
                            f"+ extension + zayif {wick_dir} fitil "
                            f"(ratio:{wick_ratio:.2f}). {side} iptal."
                        )
                        self.journal.record_rejected(
                            symbol, {"score": 0, "components": {}},
                            f"FOMO: extension + minimal {wick_dir} wick"
                        )
                        return
        except Exception as e:
            logger.debug(f"FOMO filter atlandi ({symbol}): {e}")

        # v2 GAP GUARD: son 1m mum volatilite patlamasi -> GAP_KORUMA riski
        # 21 Nisan'da GAP_KORUMA 8 kez = -$917 (en kotusu %-13 slippage).
        # Son 1m mumun range'i 14-mum ATR'nin 2x'inden buyukse piyasa soklu,
        # stop gap'lenme riski yuksek, giris yok.
        try:
            df_1m_gap = self.binance.get_klines(symbol, interval="1m", limit=30)
            if not df_1m_gap.empty and len(df_1m_gap) >= 20:
                prev_close = df_1m_gap["close"].shift(1)
                tr = pd.concat([
                    df_1m_gap["high"] - df_1m_gap["low"],
                    (df_1m_gap["high"] - prev_close).abs(),
                    (df_1m_gap["low"] - prev_close).abs(),
                ], axis=1).max(axis=1)
                atr14 = float(tr.ewm(alpha=1/14, adjust=False).mean().iloc[-2])
                last_range = float(
                    df_1m_gap["high"].iloc[-2] - df_1m_gap["low"].iloc[-2]
                )
                if atr14 > 0 and last_range > atr14 * GAP_BURST_MULT:
                    logger.warning(
                        f"{symbol} GAP GUARD - volatilite patlamasi: "
                        f"1m range {last_range:.6f} > ATR*{GAP_BURST_MULT} "
                        f"({atr14*GAP_BURST_MULT:.6f}). {side} iptal."
                    )
                    self.journal.record_rejected(
                        symbol, {"score": 0, "components": {}},
                        f"GAP GUARD: 1m range {last_range/atr14:.1f}x ATR"
                    )
                    return
        except Exception as e:
            logger.debug(f"Gap burst guard atlandi ({symbol}): {e}")

        # v2 SIKI GIRIS: volatilite + hacim tabani
        # Squeeze / olu piyasa / dusuk hacim = GAP_KORUMA ve HARD_EXIT ana sebebi
        # NOT: Binance kline'in son elemani LIVE (kapanmamis) mum — hacmi yarim
        # geliyor, RVOL artificially dusuyor. Son KAPALI mum (iloc[-2]) kullan.
        try:
            # Son 20 kapali mum (live olani atla): iloc[-21:-1]
            last20_closed = df.iloc[-21:-1]
            atr_proxy = float(
                (last20_closed["high"] - last20_closed["low"]).mean()
            )
            ref_close = float(df["close"].iloc[-2])  # son kapali kapanis
            atr_pct = atr_proxy / ref_close if ref_close > 0 else 0
            if atr_pct < STRICT_ATR_PCT_MIN:
                logger.warning(
                    f"{symbol} SIKI GIRIS - ATR dusuk: %{atr_pct*100:.2f} "
                    f"(min %{STRICT_ATR_PCT_MIN*100:.2f}). {side} iptal."
                )
                self.journal.record_rejected(
                    symbol, {"score": 0, "components": {}},
                    f"STRICT: ATR %{atr_pct*100:.2f} yetersiz"
                )
                return
            # RVOL: son KAPALI mum hacmi / oncesi 20 KAPALI mumun ort hacmi
            avg_vol = float(df["volume"].iloc[-22:-2].mean())
            last_vol = float(df["volume"].iloc[-2])
            rvol = last_vol / avg_vol if avg_vol > 0 else 0
            if rvol < STRICT_RVOL_MIN:
                logger.warning(
                    f"{symbol} SIKI GIRIS - RVOL dusuk: {rvol:.2f} "
                    f"(min {STRICT_RVOL_MIN}). {side} iptal."
                )
                self.journal.record_rejected(
                    symbol, {"score": 0, "components": {}},
                    f"STRICT: RVOL {rvol:.2f} yetersiz"
                )
                return
        except Exception as e:
            logger.debug(f"Siki giris filtresi atlandi ({symbol}): {e}")

        # BTC verisi
        btc_df = self.binance.get_klines("BTCUSDT", interval="3m", limit=200)
        if not btc_df.empty:
            btc_df = run_all_indicators(btc_df)

        current_price = df["close"].iloc[-1]

        # --- 3. SKORLAMA ---
        # Scanner'da hesaplanan setup'i kullan (cift hesaplama yapma).
        # Eger coin_profile yoksa (manuel sinyal vb.) burada yeniden hesapla.
        mood = self.scanner.market_mood if self.scanner else "NOTR"

        if side == "BUY":
            from long_strategy import (
                analyze_long_setup, setup_to_score_dict as long_to_dict,
                should_open_long
            )
            if coin_profile is not None and coin_profile.long_setup:
                setup = coin_profile.long_setup
            else:
                fr = (coin_profile.funding_rate
                      if coin_profile else self.binance.get_funding_rate(symbol))
                setup = analyze_long_setup(
                    df,
                    btc_perf_1h=self.scanner.btc_perf_1h if self.scanner else 0.0,
                    price_change_24h=(coin_profile.price_change_24h
                                       if coin_profile else 0.0),
                    funding_rate=fr,
                )
            if not should_open_long(setup, mood):
                logger.info(
                    f"{symbol} LONG skoru yetersiz: {setup['score']} (mood:{mood})"
                )
                self.journal.record_rejected(
                    symbol, {"score": setup["score"], "components": {}},
                    f"LONG skor dusuk: {setup['score']}"
                )
                return
            score = long_to_dict(setup)
        else:
            from short_strategy import (
                analyze_short_setup, setup_to_score_dict as short_to_dict,
                should_open_short
            )
            if coin_profile is not None and coin_profile.short_setup:
                setup = coin_profile.short_setup
            else:
                fr = (coin_profile.funding_rate
                      if coin_profile else self.binance.get_funding_rate(symbol))
                setup = analyze_short_setup(
                    df,
                    btc_perf_1h=self.scanner.btc_perf_1h if self.scanner else 0.0,
                    price_change_24h=(coin_profile.price_change_24h
                                       if coin_profile else 0.0),
                    funding_rate=fr,
                )
            if not should_open_short(setup, mood):
                logger.info(
                    f"{symbol} SHORT skoru yetersiz: {setup['score']} (mood:{mood})"
                )
                self.journal.record_rejected(
                    symbol, {"score": setup["score"], "components": {}},
                    f"SHORT skor dusuk: {setup['score']}"
                )
                return
            score = short_to_dict(setup)

        # --- 4. RISK HESAPLAMA ---
        stop_info = self.risk.get_adaptive_stop_loss(df, current_price, side)

        # v2 GAP GUARD: stop mesafe sanity
        # Cok yakin stop (<%0.3) = noise ile hemen tetiklenir -> HARD_EXIT birikimi
        # Cok uzak stop (>%4) = tek kayip $60+ -> 21 Nisan GAP_KORUMA olayi
        try:
            stop_dist_pct = abs(current_price - stop_info["stop_price"]) / current_price
            if stop_dist_pct < GAP_STOP_DIST_MIN:
                logger.warning(
                    f"{symbol} GAP GUARD - stop cok yakin: %{stop_dist_pct*100:.2f} "
                    f"(min %{GAP_STOP_DIST_MIN*100:.1f}). {side} iptal."
                )
                self.journal.record_rejected(
                    symbol, {"score": 0, "components": {}},
                    f"GAP GUARD: stop mesafe %{stop_dist_pct*100:.2f} cok yakin"
                )
                return
            if stop_dist_pct > GAP_STOP_DIST_MAX:
                logger.warning(
                    f"{symbol} GAP GUARD - stop cok uzak: %{stop_dist_pct*100:.2f} "
                    f"(max %{GAP_STOP_DIST_MAX*100:.1f}). {side} iptal."
                )
                self.journal.record_rejected(
                    symbol, {"score": 0, "components": {}},
                    f"GAP GUARD: stop mesafe %{stop_dist_pct*100:.2f} cok uzak"
                )
                return
        except Exception as e:
            logger.debug(f"Stop mesafe sanity atlandi ({symbol}): {e}")

        # RR (Risk/Reward) kontrolu: minimum 1:2
        # Potansiyel reward = son 20 mumun direnc/destek seviyesine mesafe
        try:
            stop_distance = abs(current_price - stop_info["stop_price"])
            if side == "BUY":
                # LONG icin direnc: son 20 mumun en yuksegi
                resistance = float(df["high"].tail(20).max())
                potential_reward = resistance - current_price
            else:
                # SHORT icin destek: son 20 mumun en dusugu
                support = float(df["low"].tail(20).min())
                potential_reward = current_price - support

            rr = potential_reward / stop_distance if stop_distance > 0 else 0
            # RR filtresi DEVRE DISI - 20-mum resistance/support formulu geç girişte
            # suni düşük çıkıyordu (neredeyse tüm sinyalleri eliyordu).
            # Sadece bilgi olarak log'lanir.
            logger.info(
                f"{symbol} RR bilgi: {rr:.2f} "
                f"(stop_dist:{stop_distance:.6f}, reward:{potential_reward:.6f}) "
                f"[filter kapali]"
            )
        except Exception as e:
            logger.debug(f"RR hesabi atlandi ({symbol}): {e}")

        # Bakiye: Binance'ten al, yoksa sabit bakiye kullan
        balance = self.binance.get_account_balance()
        if balance <= 0:
            balance = 1000.0  # Varsayilan bakiye ($1000)
            logger.info(f"Binance bakiye alinamadi, sabit bakiye: ${balance}")

        # Pozisyon: bakiyenin %10'u x 20 kaldirac = $100 x 20 = $2000 pozisyon
        quantity = self.risk.calculate_position_size(
            balance, current_price, stop_info["stop_price"],
            score["allocation_pct"]
        )

        if quantity <= 0:
            logger.error("Pozisyon buyuklugu 0.")
            return

        # --- 5. TELEGRAM PRE-TRADE ANALIZ RAPORU ---
        try:
            pt_data = self._build_pretrade_data(
                symbol=symbol, side=side, entry=current_price,
                score=score, stop_info=stop_info, quantity=quantity,
                rsi_1m=rsi_1m, rsi_5m=rsi_5m, slope_1m=slope_1m,
                df=df, coin_profile=coin_profile, mood=mood,
            )
            await self.notifier.send_pretrade_analysis(pt_data)
        except Exception as e:
            logger.error(f"Pre-trade analiz raporu gonderilemedi: {e}")

        # --- 6. SANAL ISLEM AC (Binance YOK, sadece sanal kasa) ---
        self.risk.register_trade(
            symbol=symbol, side=side,
            entry_price=current_price,
            stop_price=stop_info["stop_price"],
            quantity=quantity,
            time_limit_min=stop_info["time_limit_min"],
        )
        self.journal.record_trade_open(
            symbol, side, current_price,
            stop_info["stop_price"], quantity, score
        )
        self.wallet.open_trade(symbol, side, current_price)
        logger.info(
            f"SANAL ISLEM ACILDI: {symbol} {side} @ {current_price} | "
            f"Kasa: ${self.wallet.total_balance:.2f}"
        )

    async def _safe_monitor(self):
        """Monitor'u hata yutarak calistir - ASLA durmasin."""
        while self._monitoring:
            try:
                await self.monitor_positions()
            except Exception as e:
                logger.error(f"Monitor hatasi (yeniden basliyor): {e}")
                await asyncio.sleep(5)

    async def periodic_report(self):
        """Rapor zamanlayici:
          - Saat basinda (:00) saatlik rapor (son 1 saat ozeti + R)
          - Her gun 00:03'te 24h rapor (detayli R analizi + PDF)
        """
        await asyncio.sleep(30)  # baslangic settle
        last_hourly_key = None  # (date, hour)
        last_daily_key = None   # date
        while self._monitoring:
            try:
                now = tr_now()
                hour_key = (now.date(), now.hour)
                day_key = now.date()

                # Saat basi: dakika 0-1 penceresi, o saat icin henuz gonderilmediyse
                if now.minute < 2 and last_hourly_key != hour_key:
                    try:
                        await self._send_hourly_report(now)
                    except Exception as e:
                        logger.error(f"Hourly rapor hatasi: {e}")
                    last_hourly_key = hour_key

                # Gunluk: 00:03-00:04 penceresi (o gun henuz gonderilmediyse)
                if now.hour == 0 and 3 <= now.minute < 5 and last_daily_key != day_key:
                    try:
                        await self._send_daily_report(now)
                    except Exception as e:
                        logger.error(f"Daily rapor hatasi: {e}")
                    last_daily_key = day_key
            except Exception as e:
                logger.error(f"periodic_report iterasyon hatasi: {e}")
            await asyncio.sleep(20)

    def _collect_range(self, start, end) -> tuple[list, list]:
        """Journal'dan [start, end] araliginda acilan/kapanan trade'leri getir."""
        trades = self.journal.data.get("trades", [])
        opened: list[dict] = []
        closed: list[dict] = []
        for t in trades:
            try:
                ot = parse_iso_tr(t.get("open_time"))
                ct = parse_iso_tr(t.get("close_time")) if t.get("close_time") else None
                if ot and start <= ot <= end:
                    opened.append(t)
                if ct and start <= ct <= end:
                    closed.append(t)
            except Exception:
                continue
        return opened, closed

    def _r_summary(self, closed: list[dict]) -> dict:
        """Kapanan islemler listesinden R metriklerini hesapla."""
        r_list = [(t, *self._trade_risk_and_r(t)) for t in closed]
        valid = [(t, risk, pnl, r) for (t, risk, pnl, r) in r_list if risk > 0]
        r_mults = [r for _, _, _, r in valid]
        winners = [r for r in r_mults if r > 0]
        losers = [r for r in r_mults if r <= 0]
        return {
            "valid": valid,
            "n": len(r_mults),
            "expectancy": sum(r_mults) / len(r_mults) if r_mults else 0.0,
            "avg_win_r": sum(winners) / len(winners) if winners else 0.0,
            "avg_loss_r": sum(losers) / len(losers) if losers else 0.0,
            "avg_risk_usd": (
                sum(risk for _, risk, _, _ in valid) / len(valid)
                if valid else 0.0
            ),
            "best": max(valid, key=lambda x: x[3], default=None),
            "worst": min(valid, key=lambda x: x[3], default=None),
        }

    async def _send_hourly_report(self, now):
        """Saat basi: son 1 saatin ozeti, acilan+kapanan listesi + R."""
        w = self.wallet
        s = self.journal.get_summary()
        open_count = len(self.risk.active_trades)
        kasa_pnl_pct = (
            (w.total_balance - w.data['initial_balance'])
            / w.data['initial_balance'] * 100
            if w.data['initial_balance'] else 0
        )
        start = now - timedelta(hours=1)
        periyot = f"{start.strftime('%H:%M')} - {now.strftime('%H:%M')}"

        opened, closed = self._collect_range(start, now)
        pnl = sum(t.get("pnl") or 0 for t in closed)
        r_sum = self._r_summary(closed)

        lines = [
            f"🕒 <b>SAATLIK RAPOR</b> ({periyot}) TR",
            "━━━━━━━━━━━━━━━━━━",
            f"💼 KASA: <b>${w.total_balance:.2f}</b> "
            f"(${w.data['total_pnl']:+.2f} | %{kasa_pnl_pct:+.1f})",
            f"💵 Kullanilabilir: ${w.available_balance:.2f}",
            f"📂 Acik: {open_count} | Toplam islem: {s['total_trades']}",
            "━━━━━━━━━━━━━━━━━━",
            f"🆕 Acilan: {len(opened)} | ❎ Kapanan: {len(closed)} | "
            f"💰 <b>${pnl:+.2f}</b>",
        ]
        if r_sum["n"]:
            lines.append(
                f"📐 Exp: <b>{r_sum['expectancy']:+.2f}R</b> "
                f"(n={r_sum['n']})"
            )

        if opened:
            lines.append(f"<b>Acilanlar ({len(opened)}):</b>")
            for t in opened[:12]:
                try:
                    ot = parse_iso_tr(t.get("open_time"))
                    t_str = ot.strftime('%H:%M') if ot else "??:??"
                except Exception:
                    t_str = "??:??"
                coin = t["symbol"].replace("USDT", "")
                sd = "L" if t.get("side") == "BUY" else "S"
                entry = float(t.get("entry_price") or 0)
                risk, _, _ = self._trade_risk_and_r(t)
                lines.append(
                    f"  {t_str} {coin} {sd} @ {entry:.6g} risk ${risk:.1f}"
                )
            if len(opened) > 12:
                lines.append(f"  ... +{len(opened)-12}")

        if closed:
            lines.append(f"<b>Kapananlar ({len(closed)}):</b>")
            for t in closed[:12]:
                try:
                    ct = parse_iso_tr(t.get("close_time"))
                    t_str = ct.strftime('%H:%M') if ct else "??:??"
                except Exception:
                    t_str = "??:??"
                coin = t["symbol"].replace("USDT", "")
                sd = "L" if t.get("side") == "BUY" else "S"
                pnl_t = t.get("pnl") or 0
                _, _, r = self._trade_risk_and_r(t)
                reason = (
                    (t.get("close_reason") or "?")
                    .split("|")[0].split("@")[0].strip()
                )
                if len(reason) > 14:
                    reason = reason[:14]
                emoji = "✅" if pnl_t > 0 else "❌"
                lines.append(
                    f"  {emoji} {t_str} {coin} {sd} "
                    f"${pnl_t:+.1f} ({r:+.2f}R) {reason}"
                )
            if len(closed) > 12:
                lines.append(f"  ... +{len(closed)-12}")

        if not opened and not closed:
            lines.append("⚠️ Bu saatte islem yok.")

        await self.notifier.send_message("\n".join(lines), category="rapor")

    async def _send_daily_report(self, now):
        """Gun baslangici (00:03): son 24 saatin detayli R analizi + PDF."""
        w = self.wallet
        s = self.journal.get_summary()
        open_count = len(self.risk.active_trades)
        kasa_pnl_pct = (
            (w.total_balance - w.data['initial_balance'])
            / w.data['initial_balance'] * 100
            if w.data['initial_balance'] else 0
        )
        day_start = now - timedelta(hours=24)
        opened, closed = self._collect_range(day_start, now)
        day_pnl = sum(t.get("pnl") or 0 for t in closed)
        wins = sum(1 for t in closed if (t.get("pnl") or 0) > 0)
        losses = sum(1 for t in closed if (t.get("pnl") or 0) <= 0)
        wr = (wins / len(closed) * 100) if closed else 0
        r = self._r_summary(closed)

        lines = [
            f"📅 <b>GUNLUK RAPOR (24h)</b> {now.strftime('%d.%m.%Y %H:%M')} TR",
            "━━━━━━━━━━━━━━━━━━",
            f"💼 KASA: <b>${w.total_balance:.2f}</b> "
            f"(${w.data['total_pnl']:+.2f} | %{kasa_pnl_pct:+.1f})",
            f"💵 Kullanilabilir: ${w.available_balance:.2f}",
            f"📂 Acik: {open_count} | Toplam islem: {s['total_trades']}",
            "━━━━━━━━━━━━━━━━━━",
            f"🆕 Acilan: <b>{len(opened)}</b> | ❎ Kapanan: {len(closed)}",
            f"💰 PnL: <b>${day_pnl:+.2f}</b> | "
            f"WinRate: %{wr:.0f} ({wins}W/{losses}L)",
        ]

        if r["n"]:
            lines.append(f"🧮 <b>R ANALIZI</b> (n={r['n']})")
            lines.append(
                f"  • Ort 1R: ${r['avg_risk_usd']:.2f} | "
                f"Expectancy: <b>{r['expectancy']:+.2f}R</b>"
            )
            if r['avg_win_r']:
                winners_n = sum(1 for rm in [x[3] for x in r['valid']] if rm > 0)
                lines.append(
                    f"  • Kazanan ort: +{r['avg_win_r']:.2f}R (n={winners_n})"
                )
            if r['avg_loss_r']:
                losers_n = sum(1 for rm in [x[3] for x in r['valid']] if rm <= 0)
                lines.append(
                    f"  • Kaybeden ort: {r['avg_loss_r']:.2f}R (n={losers_n})"
                )
            if r['best']:
                t, risk, pnl, rr = r['best']
                coin = t["symbol"].replace("USDT", "")
                lines.append(
                    f"  🏆 En iyi R: <b>{rr:+.2f}R</b> ({coin} ${pnl:+.2f})"
                )
            if r['worst']:
                t, risk, pnl, rr = r['worst']
                coin = t["symbol"].replace("USDT", "")
                lines.append(
                    f"  💀 En kotu R: <b>{rr:+.2f}R</b> ({coin} ${pnl:+.2f})"
                )

        if not opened and not closed:
            lines.append("⚠️ Son 24 saatte hic islem yok.")

        lines.append("━━━━━━━━━━━━━━━━━━")
        lines.append("📎 PDF rapor hazirlaniyor...")
        await self.notifier.send_message("\n".join(lines), category="rapor")

        try:
            pdf_path = generate_pdf_report()
            await self.notifier.send_document(
                pdf_path, f"Gunluk Rapor - {now.strftime('%d.%m.%Y %H:%M')} TR"
            )
        except Exception as pdf_err:
            logger.error(f"PDF olusturma hatasi: {pdf_err}")
            await self.notifier.send_message(
                f"⚠️ PDF olusturulamadi: {pdf_err}", category="rapor",
            )


    async def market_scanner_loop(self):
        """
        Scanner bazli islem sistemi.
        Her 5dk mum kapanisinda:
          1. Market Roentgeni tara
          2. STRONG BUY -> LONG ac
          3. STRONG SELL -> SHORT ac
          4. Telegram'a rapor gonder
        """
        await asyncio.sleep(10)
        while self._monitoring:
            try:
                # Sonraki 5dk mum kapanisina senkronize ol
                now = time.time()
                next_candle = (int(now / 300) + 1) * 300
                wait = next_candle - now + 5
                logger.info(f"Sonraki mum kapanisina {wait:.0f}sn...")
                await asyncio.sleep(wait)

                logger.info("Market Scanner + Islem taramasi basliyor...")
                await self.scanner.scan()
                summary = self.scanner.get_summary()

                # Market Rontgeni'ndeki LONG ADAYLARI + SHORT ADAYLARI
                # Sadece raporda listelenenler (long_score >= 60 VEYA short_score >= 60)
                # Birlesik aday listesi skora gore sort, max 7 acilir.
                from long_strategy import should_open_long
                from short_strategy import should_open_short
                all_coins = (
                    summary.get("strong_buy", []) + summary.get("buy", [])
                    + summary.get("notr", []) + summary.get("sell", [])
                    + summary.get("strong_sell", [])
                )

                # MIN SKOR 70 (sadece guclu adaylar) + TOP 5 ranking
                MIN_SCORE = 70
                MAX_NEW_TRADES_PER_SCAN = 5

                candidates = []  # (side, coin, score)
                for c in all_coins:
                    if c.rsi >= 99:
                        continue
                    if c.long_score >= MIN_SCORE:
                        candidates.append(("BUY", c, c.long_score))
                    if c.short_score >= MIN_SCORE:
                        candidates.append(("SELL", c, c.short_score))

                # Siralama: tracked once, sonra skor, sonra RVOL
                def _priority(item):
                    side, c, score = item
                    tracked = (
                        0 if (side == "BUY" and c.previously_tracked == "long")
                        or (side == "SELL" and c.previously_tracked == "short")
                        else 1
                    )
                    return (tracked, -score, -c.rvol)

                candidates.sort(key=_priority)
                # Top 5 ile sinirla
                candidates = candidates[:MAX_NEW_TRADES_PER_SCAN]
                logger.info(
                    f"ADAYLAR (top {MAX_NEW_TRADES_PER_SCAN}): {len(candidates)} "
                    f"(min skor {MIN_SCORE}, LONG+SHORT birlesik)"
                )

                mood = summary.get("market_mood", "NOTR")
                btc_sentiment = self.scanner.btc_sentiment

                # AGGREGATE SENTIMENT GATE
                # STRONG_BEAR/BEAR (skor <= -2): LONG yasak
                # STRONG_BULL/BULL (skor >= 2): SHORT yasak
                long_blocked = btc_sentiment in ("STRONG_BEAR", "BEAR")
                short_blocked = btc_sentiment in ("STRONG_BULL", "BULL")
                if long_blocked or short_blocked:
                    blocked = []
                    if long_blocked: blocked.append("LONG")
                    if short_blocked: blocked.append("SHORT")
                    logger.info(
                        f"SENTIMENT GATE: {btc_sentiment} -> "
                        f"{','.join(blocked)} yasak (akintiya karsi gitme)"
                    )

                for side, coin, score in candidates:
                    # Sentiment gate kontrolu
                    if side == "BUY" and long_blocked:
                        continue
                    if side == "SELL" and short_blocked:
                        continue
                    # Her iterasyon basinda limit kontrol (process_signal icinde de var)
                    if not self.risk.can_open_trade():
                        logger.info(
                            f"Islem limiti ({len(self.risk.active_trades)}/7) "
                            f"doldu, tarama durdu"
                        )
                        break

                    # RVOL min filtresi (1.5x) - dual contrarian ise 0.3
                    coin_fr = getattr(coin, "funding_rate", 0.0) or 0.0
                    dual_ct = (
                        (side == "BUY" and coin_fr < 0) or
                        (side == "SELL" and coin_fr > 0)
                    )
                    rvol_min = 0.3 if dual_ct else 1.5
                    if coin.rvol < rvol_min:
                        logger.info(
                            f"{side} atlandi ({coin.symbol}): RVOL {coin.rvol:.2f}"
                            f" < {rvol_min} (hacim yetersiz)"
                        )
                        continue
                    if dual_ct and coin.rvol < 1.5:
                        logger.info(
                            f"{side} RVOL OVERRIDE ({coin.symbol}): RVOL "
                            f"{coin.rvol:.2f} [contrarian F:%{coin_fr*100:+.3f}]"
                        )

                    # Funding hard filter trading_rules.json'dan gelir
                    # (process_signal icinde abs(funding) > esik kontrolu)

                    # Mood-aware esik
                    setup = {"score": score}
                    if side == "BUY" and not should_open_long(setup, mood):
                        continue
                    if side == "SELL" and not should_open_short(setup, mood):
                        continue

                    tracked_tag = ""
                    if side == "BUY" and coin.previously_tracked == "long":
                        tracked_tag = " [TRACKED]"
                    elif side == "SELL" and coin.previously_tracked == "short":
                        tracked_tag = " [TRACKED]"

                    score_label = "LongS" if side == "BUY" else "ShortS"
                    logger.info(
                        f"{side} SIGNAL: {coin.symbol}{tracked_tag} | "
                        f"Cat:{coin.category} RVOL:{coin.rvol} "
                        f"{score_label}:{score} F:%{coin.funding_rate*100:.3f}"
                    )
                    await self.process_signal(side, coin.symbol, coin_profile=coin)

                # Telegram rapor (Market Rontgeni + Funding Rate ozeti)
                report = self.scanner.generate_telegram_report()
                await self.notifier.send_message(report, category="market")

                funding_report = self.scanner.generate_funding_report()
                await self.notifier.send_message(funding_report, category="market")

                # Watchlist guncelle
                self.scanner.update_watchlists()

            except Exception as e:
                logger.error(f"Scanner hatasi: {e}")

            await asyncio.sleep(10)  # Kisa bekleme, dongu basi senkronize ediyor

    async def _safe_scanner(self):
        """Scanner'i hata yutarak calistir."""
        while self._monitoring:
            try:
                await self.market_scanner_loop()
            except Exception as e:
                logger.error(f"Scanner crash (yeniden basliyor): {e}")
                await asyncio.sleep(30)

    # auto_scan kaldirildi - artik market_scanner_loop tek islem sistemi

    async def monitor_positions(self):
        """
        v3.0 Stop-Only + T1/T2 pozisyon takibi.
        Islem SADECE stop-loss patlarsa kapanir. Zaman limiti YOK.
        T1 (%2): breakeven | T2 (%4): kar kilidi | Trailing: kademeli daraltma.
        """
        tick = 0
        while self._monitoring:
            open_count = len(self.risk.active_trades)
            if open_count == 0:
                await asyncio.sleep(5)
                continue

            for symbol in list(self.risk.active_trades.keys()):
                trade = self.risk.active_trades[symbol]
                try:
                    current_price = self.binance.get_current_price(symbol)
                except Exception:
                    continue

                if current_price == 0:
                    continue

                # Son mumun dip/tepe verisini guncelle (trailing stop icin)
                try:
                    klines = self.binance.get_klines(symbol, interval="3m", limit=2)
                    if not klines.empty and len(klines) >= 2:
                        prev = klines.iloc[-2]
                        self.risk.update_candle_data(
                            symbol, float(prev["low"]), float(prev["high"])
                        )
                except Exception:
                    pass

                # --- $5 ZARAR: COKLU TF OYU (5m+3m+1m) / 15sn cooldown ---
                # $10 sert esik: coklu TF yine "kapat" dedi mi -> kapat
                if self.risk.should_trigger_early_warning(
                    symbol, current_price, threshold_dollars=-5.0
                ):
                    now_ts = time.time()
                    cooldown_ok = (now_ts - trade.last_exit_vote_ts) >= 15.0
                    if cooldown_ok:
                        trade.last_exit_vote_ts = now_ts
                        try:
                            tf_results = {}
                            for tf in ("5m", "3m", "1m"):
                                df_tf = self.binance.get_klines(
                                    symbol, interval=tf, limit=100
                                )
                                if df_tf.empty or len(df_tf) < 30:
                                    continue
                                df_tf = run_all_indicators(df_tf)
                                tf_results[tf] = self.risk.tf_exit_vote(
                                    df_tf, trade.side
                                )

                            if tf_results:
                                decision = self.risk.multi_tf_exit_decision(
                                    tf_results
                                )
                                pnl_usd = self.risk.get_pnl_dollars(
                                    symbol, current_price
                                )
                                hard = self.risk.should_hard_close(
                                    symbol, current_price, hard_threshold=-10.0
                                )

                                # Ilk kez tetikleniyorsa Telegram'a bildir
                                first_time = not trade.early_warning_sent
                                should_exit = (
                                    decision["decision"] == "close"
                                ) and (first_time or hard)

                                if first_time or should_exit:
                                    await self.notifier.send_multi_tf_warning(
                                        symbol, trade.side, trade.entry_price,
                                        current_price, pnl_usd,
                                        trade.current_profit_pct(current_price),
                                        tf_results, decision, hard, should_exit,
                                    )
                                    self.risk.mark_warning_sent(symbol)

                                if should_exit:
                                    reason_tag = (
                                        "HARD_EXIT" if hard else "MULTI_TF_EXIT"
                                    )
                                    reason = (
                                        f"{reason_tag} (${pnl_usd:.2f}) | "
                                        f"{decision['vote_count']}/"
                                        f"{decision['total_tf']} TF kapat"
                                    )
                                    logger.info(f"{reason_tag}: {symbol} | {reason}")
                                    self.journal.record_trade_close(
                                        symbol, current_price, reason
                                    )
                                    pnl = self.wallet.close_trade(
                                        symbol, trade.side, trade.entry_price,
                                        current_price, reason
                                    )
                                    self.risk.close_trade(symbol, reason)
                                    self._register_close_result(symbol, pnl or 0.0)
                                    continue
                        except Exception as e:
                            logger.error(f"Coklu TF oyu hatasi ({symbol}): {e}")

                should_close, reason = self.risk.should_close(symbol, current_price)

                if should_close:
                    logger.info(f"SANAL KAPATILIYOR: {symbol} | {reason}")

                    # Telegram rapor
                    try:
                        await self.notifier.send_close_report(
                            symbol, trade.side, trade.entry_price,
                            current_price, reason
                        )
                    except Exception as e:
                        logger.error(f"Telegram rapor hatasi ({symbol}): {e}")

                    # Sanal kasa + journal guncelle
                    self.journal.record_trade_close(symbol, current_price, reason)
                    pnl = self.wallet.close_trade(
                        symbol, trade.side, trade.entry_price,
                        current_price, reason
                    )
                    self.risk.close_trade(symbol, reason)
                    self._register_close_result(symbol, pnl or 0.0)

            # Her 30 saniyede durum logu
            tick += 1
            if tick % 10 == 0:
                statuses = []
                for sym, t in self.risk.active_trades.items():
                    try:
                        p = self.binance.get_current_price(sym)
                        pct = t.current_profit_pct(p)
                        statuses.append(f"{sym}:%{pct:+.1f}")
                    except Exception:
                        pass
                if statuses:
                    logger.info(f"MONITOR: {' | '.join(statuses)}")

            await asyncio.sleep(3)

    async def handle_status_command(self, update):
        """'/status' komutu icin handler."""
        balance = self.binance.get_account_balance()
        await self.notifier.send_status(
            self.risk.open_trade_count, balance
        )

    async def handle_durum_command(self):
        """/durum komutu - detayli rapor (SANAL pozisyonlar)."""
        # Oncelikle KASA raporu gonder
        await self.notifier.send_message(self.wallet.get_report())

        # Sanal moda gore - Binance yerine active_trades'ten okuyoruz
        positions = []
        for sym, trade in self.risk.active_trades.items():
            try:
                mark = self.binance.get_current_price(sym)
            except Exception:
                mark = trade.entry_price
            if mark == 0:
                mark = trade.entry_price

            if trade.side == "BUY":
                pnl = (mark - trade.entry_price) * trade.quantity
            else:
                pnl = (trade.entry_price - mark) * trade.quantity

            positions.append({
                "symbol": sym,
                "side": trade.side,
                "entry_price": trade.entry_price,
                "mark_price": mark,
                "unrealized_pnl": pnl,
                "quantity": trade.quantity,
            })

        await self.notifier.send_full_report(
            self.wallet.total_balance, positions, self.risk.active_trades
        )

        # Journal ozeti
        s = self.journal.get_summary()
        await self.notifier.send_message(
            f"📒 <b>ISLEM GECMISI</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Toplam islem: {s['total_trades']} | Acik: {s['open']}\n"
            f"Kazanan: {s['wins']} | Kaybeden: {s['losses']}\n"
            f"Win Rate: <b>%{s['win_rate']:.0f}</b>\n"
            f"Toplam PnL: <b>${s['total_pnl']:+.2f}</b>\n"
            f"Ort. kazanc: ${s['avg_win']:.2f} | Ort. kayip: ${s['avg_loss']:.2f}\n"
            f"Reddedilen: {s['rejected_count']} | Tarama: {s['scan_count']}"
        )

        # Coin listeleri
        await self.notifier.send_message(self.coin_lists.get_report())

    async def handle_rapor_command(self):
        """/rapor komutu - anlik PDF rapor olustur ve gonder."""
        try:
            pdf_path = generate_pdf_report()
            await self.notifier.send_document(pdf_path, "Anlik Detay Raporu")
        except Exception as e:
            logger.error(f"PDF rapor hatasi: {e}")
            await self.notifier.send_message(f"PDF olusturulamadi: {e}")

    async def handle_funding_command(self):
        """/funding komutu - aday coinlerin funding rate analizi."""
        try:
            funding_report = self.scanner.generate_funding_report()
            await self.notifier.send_message(funding_report)
        except Exception as e:
            logger.error(f"Funding raporu hatasi: {e}")
            await self.notifier.send_message(f"Funding rapor hatasi: {e}")

    async def handle_market_command(self):
        """/market komutu - Market Roentgeni simdi tara."""
        try:
            await self.scanner.scan()
            report = self.scanner.generate_telegram_report()
            await self.notifier.send_message(report)
            self.scanner.update_watchlists()
        except Exception as e:
            logger.error(f"Market scanner hatasi: {e}")
            await self.notifier.send_message(f"Scanner hatasi: {e}")

    async def handle_watchlist_command(self):
        """/watchlist komutu."""
        await self.notifier.send_message(self.scanner.get_watchlist_report())

    async def handle_depth_callback(self, query, symbol):
        """Buton: 📊 Derinlik - Binance orderbook ozeti gonder."""
        try:
            book = self.binance.get_orderbook_summary(symbol, depth=20)
            if not book:
                await query.message.reply_text(
                    f"⚠️ {symbol} orderbook alinamadi."
                )
                return
            ratio = book["ratio"]
            verdict = ("🟢 Alim baskin" if ratio > 1.3
                       else "🔴 Satim baskin" if ratio < 0.77
                       else "⚪ Dengeli")
            text = (
                f"📊 <b>DERINLIK: {symbol}</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"{verdict}\n"
                f"💰 Alim (bids): ${book['bids_total']:,.0f}\n"
                f"💰 Satim (asks): ${book['asks_total']:,.0f}\n"
                f"⚖️ Oran (bids/asks): <b>{ratio:.2f}</b>\n"
                f"📍 En yuksek alim: {book['top_bid']}\n"
                f"📍 En dusuk satim: {book['top_ask']}\n"
                f"📏 Spread: %{book['spread_pct']:.3f}"
            )
            await query.message.reply_text(text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Derinlik callback hatasi: {e}")
            await query.message.reply_text(f"Hata: {e}")

    async def handle_cancel_callback(self, query, symbol):
        """Buton: 🚫 Iptal - sanal pozisyonu manuel kapat."""
        try:
            trade = self.risk.active_trades.get(symbol)
            if not trade:
                await query.message.reply_text(
                    f"⚠️ {symbol} icin acik pozisyon yok."
                )
                return

            try:
                current_price = self.binance.get_current_price(symbol)
            except Exception:
                current_price = trade.entry_price

            reason = "MANUAL_CANCEL (buton)"
            self.journal.record_trade_close(symbol, current_price, reason)
            pnl = self.wallet.close_trade(
                symbol, trade.side, trade.entry_price, current_price, reason
            )
            self.risk.close_trade(symbol, reason)
            self._register_close_result(symbol, pnl or 0.0)

            await query.message.reply_text(
                f"✅ <b>{symbol} IPTAL EDILDI</b>\n"
                f"Giris: {trade.entry_price} | Cikis: {current_price}\n"
                f"PnL: <b>${pnl:+.2f}</b>",
                parse_mode="HTML",
            )
            logger.info(f"MANUEL IPTAL: {symbol} | PnL: ${pnl:.2f}")
        except Exception as e:
            logger.error(f"Iptal callback hatasi: {e}")
            await query.message.reply_text(f"Hata: {e}")

    async def handle_resetkasa_command(self, update):
        """/resetkasa EVET onayi sonrasi kasayi sifirla."""
        try:
            # Active trades + journal + wallet temizle
            for sym in list(self.risk.active_trades.keys()):
                self.risk.close_trade(sym, "RESET")
            self.journal.reset() if hasattr(self.journal, "reset") else None
            self.wallet.reset()
            await update.message.reply_text(
                f"✅ <b>KASA SIFIRLANDI</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"💼 Yeni kasa: <b>${self.wallet.total_balance:.2f}</b>\n"
                f"📂 Acik islem: 0\n"
                f"📊 Journal: temizlendi",
                parse_mode="HTML",
            )
            logger.info("KASA RESET: /resetkasa ile sifirlandi")
        except Exception as e:
            logger.error(f"Reset hatasi: {e}")
            await update.message.reply_text(f"❌ Reset hatasi: {e}")

    async def handle_pozisyonlar_command(self):
        """/pozisyonlar - acik LONG/SHORT pozisyonlar (sanal)."""
        trades = self.risk.active_trades

        if not trades:
            await self.notifier.send_message(
                f"📂 <b>POZISYONLAR</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"Acik pozisyon yok.\n\n"
                f"💼 Kasa: ${self.wallet.total_balance:.2f}\n"
                f"💵 Kullanilabilir: ${self.wallet.available_balance:.2f}"
            )
            return

        long_list = []
        short_list = []
        total_pnl = 0

        for sym, trade in trades.items():
            try:
                price = self.binance.get_current_price(sym)
            except Exception:
                price = trade.entry_price

            if price == 0:
                price = trade.entry_price

            pct = trade.current_profit_pct(price)
            # Notional bazli PnL ($1000)
            notional = trade.quantity * trade.entry_price
            pnl = (pct / 100) * notional
            total_pnl += pnl

            line = {
                "symbol": sym,
                "entry": trade.entry_price,
                "current": price,
                "pct": pct,
                "pnl": pnl,
                "stop": trade.stop_price,
                "elapsed": trade.elapsed_minutes,
                "breakeven": trade.breakeven_hit,
            }

            if trade.side == "BUY":
                long_list.append(line)
            else:
                short_list.append(line)

        lines = [
            f"📂 <b>ACIK POZISYONLAR</b>",
            f"━━━━━━━━━━━━━━━━━━",
            f"💼 Kasa: ${self.wallet.total_balance:.2f}",
            f"💰 Acik PnL: <b>${total_pnl:+.2f}</b>",
            f"📊 Toplam: {len(trades)} | 🟢 LONG: {len(long_list)} | 🔴 SHORT: {len(short_list)}",
        ]

        if long_list:
            lines.append(f"\n🟢 <b>LONG POZISYONLAR ({len(long_list)})</b>")
            for p in sorted(long_list, key=lambda x: x["pnl"], reverse=True):
                coin = p["symbol"].replace("USDT", "")
                emoji = "🟢" if p["pnl"] >= 0 else "🔴"
                be_tag = " 🛡" if p["breakeven"] else ""
                lines.append(
                    f"{emoji} <b>{coin}</b>{be_tag}\n"
                    f"   Giris: {p['entry']} | Simdi: {p['current']}\n"
                    f"   PnL: <b>${p['pnl']:+.2f}</b> (%{p['pct']:+.2f})\n"
                    f"   Stop: {p['stop']:.6f} | Sure: {p['elapsed']:.0f}dk"
                )

        if short_list:
            lines.append(f"\n🔴 <b>SHORT POZISYONLAR ({len(short_list)})</b>")
            for p in sorted(short_list, key=lambda x: x["pnl"], reverse=True):
                coin = p["symbol"].replace("USDT", "")
                emoji = "🟢" if p["pnl"] >= 0 else "🔴"
                be_tag = " 🛡" if p["breakeven"] else ""
                lines.append(
                    f"{emoji} <b>{coin}</b>{be_tag}\n"
                    f"   Giris: {p['entry']} | Simdi: {p['current']}\n"
                    f"   PnL: <b>${p['pnl']:+.2f}</b> (%{p['pct']:+.2f})\n"
                    f"   Stop: {p['stop']:.6f} | Sure: {p['elapsed']:.0f}dk"
                )

        await self.notifier.send_message("\n".join(lines))

    def run(self):
        """Botu baslat."""
        logger.info("Bot baslatiliyor...")

        # Telegram receiver olustur
        receiver = TelegramSignalReceiver(on_signal_callback=self.process_signal)
        receiver.status_callback = self.handle_status_command
        receiver.scan_callback = self.handle_market_command
        receiver.durum_callback = self.handle_durum_command
        receiver.rapor_callback = self.handle_rapor_command
        receiver.market_callback = self.handle_market_command
        receiver.watchlist_callback = self.handle_watchlist_command
        receiver.pozisyonlar_callback = self.handle_pozisyonlar_command
        receiver.reset_callback = self.handle_resetkasa_command
        receiver.depth_callback = self.handle_depth_callback
        receiver.cancel_callback = self.handle_cancel_callback
        receiver.funding_callback = self.handle_funding_command
        app = receiver.build_app()

        async def post_init(application):
            await receiver._drop_pending(application)

            # Ikinci botu (varsa) baslat - komutlar her iki botta da calissin
            app2 = receiver.build_secondary_app()
            if app2 is not None:
                try:
                    await app2.initialize()
                    await app2.bot.delete_webhook(drop_pending_updates=True)
                    await app2.start()
                    await app2.updater.start_polling(drop_pending_updates=True)
                    logger.info("Ikinci Telegram botu polling basladi.")
                except Exception as e:
                    logger.error(f"Ikinci bot baslatilamadi: {e}")

            # Recovery: aktif islemler json'dan yuklendi mi?
            recovered = list(self.risk.active_trades.keys())
            recovery_text = ""
            if recovered:
                lines = [f"\n♻️ <b>RECOVERY: {len(recovered)} pozisyon yuklendi</b>"]
                for sym in recovered:
                    t = self.risk.active_trades[sym]
                    side_txt = "LONG" if t.side == "BUY" else "SHORT"
                    be = " 🛡" if t.breakeven_hit else ""
                    lines.append(
                        f"  {sym} {side_txt}{be} @ {t.entry_price} | Stop: {t.stop_price}"
                    )
                recovery_text = "\n".join(lines)

            # Sanal kasa modu - Binance recovery yok
            await self.notifier.send_message(
                f"🤖 <b>Bot baslatildi (SANAL MOD)</b>\n"
                f"💼 Kasa: ${self.wallet.total_balance:.2f}\n"
                f"📊 Acik islem: {len(recovered)}/{config.MAX_OPEN_TRADES}\n"
                f"💵 Kullanilabilir: ${self.wallet.available_balance:.2f}"
                f"{recovery_text}"
            )

            # Monitor ve scan task'larini baslat
            loop = asyncio.get_event_loop()
            loop.create_task(self._safe_monitor())
            loop.create_task(self._safe_scanner())
            loop.create_task(self.periodic_report())
            # auto_shutdown kaldirildi - bot 7/24 calisir, pm2 yonetir
            logger.info(">>> MONITOR + SCANNER + SAATLIK PDF RAPOR BASLATILDI (sonsuz) <<<")

        app.post_init = post_init

        logger.info("Telegram dinleniyor... Sinyal bekleniyor.")
        logger.info(f"Mod: {'TESTNET' if config.BINANCE_TESTNET else 'CANLI'}")
        logger.info(f"Max islem: {config.MAX_OPEN_TRADES}")
        logger.info(f"Market cap: ${config.MIN_MARKET_CAP:,.0f}-${config.MAX_MARKET_CAP:,.0f}")
        logger.info(f"Min skor: {config.MIN_CONFIDENCE_SCORE}")

        # Polling baslat
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    bot = TradingBot()
    bot.run()
