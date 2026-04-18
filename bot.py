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

        # Funding hard filter (abs > %0.15 -> islem yapma)
        # OVERRIDE: Scanner + funding raporu ayni contrarian yonde ise atlanir.
        #   side=BUY  + fr<0 (kalabalik SHORT) -> contrarian LONG onaylanir
        #   side=SELL + fr>0 (kalabalik LONG)  -> contrarian SHORT onaylanir
        try:
            fr = self.binance.get_funding_rate(symbol)
            if self.rules.is_funding_blocked(fr):
                contrarian_match = (
                    (side == "BUY" and fr < 0) or (side == "SELL" and fr > 0)
                )
                if contrarian_match:
                    logger.info(
                        f"{symbol} FUNDING OVERRIDE: %{fr*100:+.4f} "
                        f"{side} contrarian (scanner+funding ayni yon)"
                    )
                else:
                    logger.warning(
                        f"{symbol} FUNDING BLOCKED: %{fr*100:+.4f} > "
                        f"%{self.rules.funding_threshold*100:.3f}. "
                        f"{self.rules.blacklist_reason}"
                    )
                    return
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

                if side == "BUY":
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
                    # 1m RSI slope cok negatifse = giris yorgun
                    if slope_1m < -3.5:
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
                    if slope_1m > 3.5:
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
        # Wick varsa = saticilar/alicilar var, donus baslamis olabilir -> daha guvenli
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

        # RR (Risk/Reward) kontrolu: minimum 1:2
        # Reward = max(son 50 mumun resistance/support mesafesi, 1.5 x ATR)
        # (20 mum tepesi genelde giris fiyatina yakin -> reward suni kucuk cikar)
        try:
            stop_distance = abs(current_price - stop_info["stop_price"])
            atr_val = float(df["atr"].iloc[-1]) if "atr" in df.columns else 0.0
            atr_target = 1.5 * atr_val
            if side == "BUY":
                resistance_50 = float(df["high"].tail(50).max())
                structural_reward = resistance_50 - current_price
                potential_reward = max(structural_reward, atr_target)
            else:
                support_50 = float(df["low"].tail(50).min())
                structural_reward = current_price - support_50
                potential_reward = max(structural_reward, atr_target)

            rr = potential_reward / stop_distance if stop_distance > 0 else 0
            # MIN_RR: normal 1.5, contrarian override (skor>=70 + funding zit yon) 1.0
            scanner_score = 0
            scanner_fr = 0.0
            if coin_profile is not None:
                scanner_fr = getattr(coin_profile, "funding_rate", 0.0) or 0.0
                scanner_score = (getattr(coin_profile, "long_score", 0) if side == "BUY"
                                 else getattr(coin_profile, "short_score", 0))
            rr_contrarian = (
                scanner_score >= 70 and (
                    (side == "BUY" and scanner_fr < 0) or
                    (side == "SELL" and scanner_fr > 0)
                )
            )
            min_rr = 1.0 if rr_contrarian else 1.5
            if rr < min_rr:
                logger.warning(
                    f"{symbol} RR YETERSIZ: {rr:.2f} < {min_rr} "
                    f"(stop_dist:{stop_distance:.6f}, reward:{potential_reward:.6f}). "
                    f"{side} iptal."
                )
                self.journal.record_rejected(
                    symbol, {"score": score.get("score", 0), "components": {}},
                    f"RR {rr:.2f} < {min_rr} (yetersiz reward)"
                )
                return
            if rr_contrarian and rr < 1.5:
                logger.info(
                    f"{symbol} RR OVERRIDE: {rr:.2f} kabul "
                    f"(skor {scanner_score} + contrarian F:%{scanner_fr*100:+.3f})"
                )
            else:
                logger.info(f"{symbol} RR: {rr:.2f} (>= {min_rr} OK)")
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

        # --- 5. TELEGRAM RAPOR ---
        await self.notifier.send_signal_report(
            symbol, side, score, stop_info, quantity
        )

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
        """Her 1 saatte: saatlik metin + 24h analiz + PDF rapor."""
        await asyncio.sleep(60)
        while self._monitoring:
            try:
                w = self.wallet
                s = self.journal.get_summary()
                open_count = len(self.risk.active_trades)
                kasa_pnl_pct = ((w.total_balance - w.data['initial_balance'])
                                / w.data['initial_balance']) * 100

                # Saat araligi: son 1 saat (TR)
                now = tr_now()
                start = now - timedelta(hours=1)
                periyot = (
                    f"{start.strftime('%H:%M')} - {now.strftime('%H:%M')}"
                )

                # --- SON 1 SAAT analizi (journal trades) ---
                trades = self.journal.data.get("trades", [])
                hour_open: list[dict] = []
                hour_close: list[dict] = []
                day_open: list[dict] = []
                day_close: list[dict] = []
                day_start = now - timedelta(hours=24)

                for t in trades:
                    try:
                        ot = parse_iso_tr(t.get("open_time"))
                        ct = parse_iso_tr(t.get("close_time")) if t.get("close_time") else None
                        if ot and start <= ot <= now:
                            hour_open.append(t)
                        if ot and day_start <= ot <= now:
                            day_open.append(t)
                        if ct and start <= ct <= now:
                            hour_close.append(t)
                        if ct and day_start <= ct <= now:
                            day_close.append(t)
                    except Exception:
                        continue

                hour_pnl = sum(t.get("pnl") or 0 for t in hour_close)
                day_pnl = sum(t.get("pnl") or 0 for t in day_close)
                day_wins = sum(1 for t in day_close if (t.get("pnl") or 0) > 0)
                day_losses = sum(1 for t in day_close if (t.get("pnl") or 0) <= 0)
                day_win_rate = (
                    (day_wins / len(day_close) * 100) if day_close else 0
                )

                # En karli/zararli kapanan (24h)
                top_win = max(day_close, key=lambda x: x.get("pnl") or 0,
                              default=None) if day_close else None
                top_loss = min(day_close, key=lambda x: x.get("pnl") or 0,
                               default=None) if day_close else None

                # Saatlik ozet mesaji
                msg_lines = [
                    f"📄 <b>SAATLIK RAPOR</b> ({periyot}) TR",
                    f"━━━━━━━━━━━━━━━━━━",
                    f"💼 KASA: <b>${w.total_balance:.2f}</b> "
                    f"(${w.data['total_pnl']:+.2f} | %{kasa_pnl_pct:+.1f})",
                    f"💵 Kullanilabilir: ${w.available_balance:.2f}",
                    f"📂 Acik: {open_count} | Toplam islem: {s['total_trades']}",
                    f"━━━━━━━━━━━━━━━━━━",
                    f"⏱ <b>SON 1 SAAT</b>",
                    f"  🆕 Acilan: {len(hour_open)} | "
                    f"❎ Kapanan: {len(hour_close)}",
                    f"  💰 PnL: <b>${hour_pnl:+.2f}</b>",
                ]

                if hour_open:
                    msg_lines.append(
                        "  Acilanlar: " + ", ".join(
                            t["symbol"].replace("USDT", "")
                            for t in hour_open[:8]
                        )
                    )
                if hour_close:
                    msg_lines.append(
                        "  Kapananlar: " + ", ".join(
                            f"{t['symbol'].replace('USDT','')}({(t.get('pnl') or 0):+.1f})"
                            for t in hour_close[:8]
                        )
                    )

                msg_lines.append(f"━━━━━━━━━━━━━━━━━━")
                msg_lines.append(f"📅 <b>SON 24 SAAT</b>")
                msg_lines.append(
                    f"  🆕 Acilan: {len(day_open)} | "
                    f"❎ Kapanan: {len(day_close)}"
                )
                msg_lines.append(
                    f"  💰 PnL: <b>${day_pnl:+.2f}</b> | "
                    f"WinRate: %{day_win_rate:.0f} "
                    f"({day_wins}W/{day_losses}L)"
                )

                if top_win and (top_win.get("pnl") or 0) > 0:
                    coin = top_win["symbol"].replace("USDT", "")
                    msg_lines.append(
                        f"  🏆 En karli: <b>{coin}</b> "
                        f"${top_win['pnl']:+.2f} "
                        f"(%{top_win.get('pnl_pct') or 0:+.1f})"
                    )
                if top_loss and (top_loss.get("pnl") or 0) < 0:
                    coin = top_loss["symbol"].replace("USDT", "")
                    msg_lines.append(
                        f"  💀 En zararli: <b>{coin}</b> "
                        f"${top_loss['pnl']:+.2f} "
                        f"(%{top_loss.get('pnl_pct') or 0:+.1f})"
                    )

                # 24h hic islem yoksa not
                if not day_open and not day_close:
                    msg_lines.append(
                        "  ⚠️ Son 24 saatte islem acilmadi/kapanmadi"
                    )

                msg_lines.append(f"━━━━━━━━━━━━━━━━━━")
                msg_lines.append("📎 PDF rapor hazirlaniyor...")

                await self.notifier.send_message(
                    "\n".join(msg_lines), category="rapor"
                )

                # PDF olustur ve gonder
                try:
                    pdf_path = generate_pdf_report()
                    await self.notifier.send_document(
                        pdf_path,
                        f"Saatlik Rapor - {now.strftime('%d.%m.%Y %H:%M')} TR"
                    )
                except Exception as pdf_err:
                    logger.error(f"PDF olusturma hatasi: {pdf_err}")
                    await self.notifier.send_message(
                        f"⚠️ PDF olusturulamadi: {pdf_err}",
                        category="rapor",
                    )
            except Exception as e:
                logger.error(f"Periyodik rapor hatasi: {e}")

            await asyncio.sleep(3600)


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

                # MIN SKOR 65 + TOP 5 ranking
                MIN_SCORE = 65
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

                    # RVOL min filtresi (1.5x - gercek hacim sarti)
                    # OVERRIDE: skor >=70 + contrarian yon (side+funding uyumu)
                    # varsa esik 1.5 -> 0.3. Ikili onay zaten guclu sinyal.
                    contrarian_rvol_override = (
                        score >= 70 and (
                            (side == "BUY" and coin.funding_rate < 0) or
                            (side == "SELL" and coin.funding_rate > 0)
                        )
                    )
                    rvol_min = 0.3 if contrarian_rvol_override else 1.5
                    if coin.rvol < rvol_min:
                        logger.info(
                            f"{side} atlandi ({coin.symbol}): RVOL {coin.rvol:.2f}"
                            f" < {rvol_min} (hacim yetersiz)"
                        )
                        continue
                    if contrarian_rvol_override and coin.rvol < 1.5:
                        logger.info(
                            f"{side} RVOL OVERRIDE ({coin.symbol}): "
                            f"RVOL {coin.rvol:.2f} kabul (skor {score} + "
                            f"contrarian F:%{coin.funding_rate*100:+.3f})"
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
                                    self.wallet.close_trade(
                                        symbol, trade.side, trade.entry_price,
                                        current_price, reason
                                    )
                                    self.risk.close_trade(symbol, reason)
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
