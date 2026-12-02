Zaman DilimiÖncelikli OdakÖnerilen İndikatör Kombinasyonu1 DakikaAnlık MomentumVWAP + StochRSI + 9 EMA. (Hızlı giriş-çıkış için)3 DakikaMikro TrendMACD + 21 EMA + Bollinger Bantları. (Trend takibi için)5 DakikaYapısal Onay200 EMA + RSI + Hacim (RVOL). (Güçlü sinyal onayı için)

5 Dakikalıkta ana yönü (trend) belirle.

1 Dakikalıkta StochRSI veya EMA kesişimi ile "sniper" girişi yap.

Pandas TA
TA-Lib
CCXT için websocket ile anlık veri al 

Katman: Trend Onayı (5 Dakikalık Grafik)
İşlem yönünü belirler. 1 dakikalık grafik ne derse desin, 5 dakikalığa karşı işlem açılmaz.

Long Şartı: Fiyat > 50 EMA ve VWAP.

Short Şartı: Fiyat < 50 EMA ve VWAP.

atman: Tetikleyici ve Hacim Onayı (1 Dakikalık Grafik)
Asıl "giriş" emrinin verildiği yerdir.

RVOL Kontrolü: Mevcut 1 dakikalık hacim, son 20 mumun hacim ortalamasının en az 1.5 katı (RVOL > 1.5) olmalı.

StochRSI Onayı: * Long: StochRSI < 20 seviyesinden yukarı kesişim yapmalı (K > D).

Short: StochRSI > 80 seviyesinden aşağı kesişim yapmalı (K < D).

Take Profit (TP): Fiyat Bollinger Üst Bandı'na değdiğinde veya StochRSI ters yönde 80/20'ye ulaştığında kademeli kapat.

Stop Loss (SL): İşleme giriş mumu altındaki en düşük seviyenin (low) bir tık altı veya ATR * 1.5 mesafesi.

import pandas_ta as ta

def check_trade_signal(df_1m, df_5m, current_time):
    # 1. ZAMAN FİLTRESİ
    if is_manipulation_hour(current_time):
        return "WAIT"

    # 2. ÜST ZAMAN DİLİMİ (5m) KONTROLÜ
    ema_5m = ta.ema(df_5m['close'], length=50)
    last_close_5m = df_5m['close'].iloc[-1]
    
    trend = "BULL" if last_close_5m > ema_5m.iloc[-1] else "BEAR"

    # 3. ALT ZAMAN DİLİMİ (1m) HESAPLAMALARI
    stoch_rsi = ta.stochrsi(df_1m['close'])
    rvol = df_1m['volume'].iloc[-1] / df_1m['volume'].tail(20).mean()
    
    # 4. GİRİŞ STRATEJİSİ
    # Long Giriş: Trend yukarı + Aşırı satım + Hacim patlaması
    if trend == "BULL":
        if stoch_rsi['STOCHRSIk_14_14_3_3'].iloc[-1] < 20 and rvol > 1.5:
            return "ENTER_LONG"
            
    # Short Giriş: Trend aşağı + Aşırı alım + Hacim patlaması
    elif trend == "BEAR":
        if stoch_rsi['STOCHRSIk_14_14_3_3'].iloc[-1] > 80 and rvol > 1.5:
            return "ENTER_SHORT"

    return "HOLD"

    