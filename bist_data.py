from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import threading
import time
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

_SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=16, pool_maxsize=16)
_SESSION.mount("https://", _ADAPTER)
_SESSION.mount("http://", _ADAPTER)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}

# 15 dakikalık günlük OHLCV önbelleği (tarama sırasında 30 hisseyi her 15 sn'de tekrar indirmez!)
_OHLCV_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
_OHLCV_LOCK = threading.Lock()
_OHLCV_TTL_SEC = 900.0


_USD_TRY_CACHE: tuple[float, float] = (0.0, 35.0)
_BINANCE_CACHE: tuple[float, dict] = (0.0, {})


def normalize_bist_symbol(symbol: str) -> str:
    clean = symbol.strip().upper().replace(".IS", "").replace("-USD", "").replace("-TRY", "")
    return f"{clean}-USD"


def _get_usd_try_rate() -> float:
    global _USD_TRY_CACHE
    now = time.time()
    if (now - _USD_TRY_CACHE[0]) < 60.0 and _USD_TRY_CACHE[1] > 1.0:
        return _USD_TRY_CACHE[1]
    son, _, _ = _fetch_yahoo_realtime_quote("TRY=X")
    if son and son > 1.0:
        _USD_TRY_CACHE = (now, float(son))
        return float(son)
    try:
        r = _SESSION.get("https://open.er-api.com/v6/latest/USD", headers=HEADERS, timeout=4).json()
        rate = float((r.get("rates") or {}).get("TRY") or 0.0)
        if rate > 1.0:
            _USD_TRY_CACHE = (now, rate)
            return rate
    except Exception:
        pass
    return _USD_TRY_CACHE[1] if _USD_TRY_CACHE[1] > 1.0 else 35.0


def _fetch_binance_try_prices() -> dict:
    """Tek istekle Binance TRY ve USDT paritelerinden canlı coin TL fiyatlarını çeker."""
    global _BINANCE_CACHE
    now = time.time()
    if (now - _BINANCE_CACHE[0]) < 15.0 and _BINANCE_CACHE[1]:
        return _BINANCE_CACHE[1]
    out: dict[str, dict] = {}
    try:
        resp = _SESSION.get("https://api.binance.com/api/v3/ticker/24hr", headers=HEADERS, timeout=5)
        if resp.status_code == 200:
            rows = resp.json()
            usd_try = _get_usd_try_rate()
            usdt_map: dict[str, dict] = {}
            for row in rows:
                sym = str(row.get("symbol", "")).upper()
                try:
                    last_p = float(row.get("lastPrice") or 0.0)
                    chg_p = float(row.get("priceChangePercent") or 0.0)
                except (TypeError, ValueError):
                    continue
                if last_p <= 0:
                    continue
                if sym.endswith("TRY") and len(sym) > 3:
                    coin = sym[:-3]
                    out[coin] = {"fiyat": last_p, "degisim": chg_p}
                elif sym.endswith("USDT") and len(sym) > 4:
                    coin = sym[:-4]
                    usdt_map[coin] = {"fiyat": last_p * usd_try, "degisim": chg_p}
            for coin, info in usdt_map.items():
                if coin not in out:
                    out[coin] = info
            if out:
                _BINANCE_CACHE = (now, out)
    except Exception:
        pass
    return out


def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _fetch_yahoo_chart_df(yf_symbol: str, range_str: str = "3mo", interval: str = "1d") -> pd.DataFrame:
    """Doğrudan Yahoo Chart v8 API kullanır; 15 dk günlük veri önbelleği ile çok hızlıdır."""
    cache_key = f"{yf_symbol}:{range_str}:{interval}"
    if interval == "1d":
        with _OHLCV_LOCK:
            cached = _OHLCV_CACHE.get(cache_key)
            if cached and (time.time() - cached[0]) < _OHLCV_TTL_SEC:
                return cached[1].copy()

    for host in ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]:
        url = f"https://{host}/v8/finance/chart/{yf_symbol}?range={range_str}&interval={interval}"
        try:
            resp = _SESSION.get(url, headers=HEADERS, timeout=6)
            if resp.status_code != 200:
                continue
            data = resp.json()
            result = (data.get("chart") or {}).get("result")
            if not result:
                continue
            r0 = result[0]
            timestamps = r0.get("timestamp") or []
            quote = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            if not timestamps or not quote:
                continue
            df = pd.DataFrame(
                {
                    "Open": quote.get("open"),
                    "High": quote.get("high"),
                    "Low": quote.get("low"),
                    "Close": quote.get("close"),
                    "Volume": quote.get("volume"),
                },
                index=pd.to_datetime(timestamps, unit="s"),
            )
            df = df.dropna(subset=["Close"])
            if not df.empty:
                if interval == "1d":
                    with _OHLCV_LOCK:
                        _OHLCV_CACHE[cache_key] = (time.time(), df.copy())
                return df
        except Exception:
            continue
    return pd.DataFrame()


def _to_float(value) -> float:
    """Midas alanlarını güvenle sayıya çevirir.

    API sayısal değer döndürür (80.45). Eski kod noktayı binlik ayırıcı sanıp
    silerek fiyatı 100 kat şişiriyordu (8045). Metin gelirse Türkçe biçim
    (1.234,56) de desteklenir.
    """
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("%", "").replace("\u20ba", "").replace(" ", "")
    if not text:
        return 0.0
    if "," in text:
        # Türkçe biçim: nokta binlik, virgül ondalık.
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _fetch_midas_table_fallback() -> dict:
    """Tek bir HTTP isteğiyle tüm BIST canlı fiyatlarını (~150ms) çeker."""
    url = "https://www.getmidas.com/wp-json/midas-api/v1/midas_table_data?sortId=&return=table"
    try:
        resp = _SESSION.get(url, headers=HEADERS, timeout=6)
        if resp.status_code != 200:
            return {}
        rows = resp.json()
        # Midas API bazen gövdeyi çift kodlanmış JSON (JSON içinde string) döndürür.
        # Bu durumda bir kez daha çöz; aksi halde canlı fiyatlar hiç okunmaz.
        if isinstance(rows, str):
            try:
                rows = json.loads(rows)
            except (ValueError, TypeError):
                return {}
        if not isinstance(rows, list):
            return {}
        out = {}
        for row in rows:
            code = str(row.get("Code", "")).strip().upper()
            if not code:
                continue
            last_p = _to_float(row.get("Last"))
            chg_p = _to_float(row.get("DailyChangePercent"))
            if last_p > 0:
                out[code] = {"fiyat": last_p, "degisim": chg_p}
        return out
    except Exception:
        return {}


def _build_snapshot_from_df(clean_code: str, df: pd.DataFrame, bist100_ozet: str = "Takip") -> dict:
    df = df.dropna(subset=["Close"]).copy()
    if df.empty:
        raise ValueError(f"{clean_code} için kapanış verisi boş.")

    close = df["Close"].astype(float)
    high = df["High"].astype(float) if "High" in df else close
    low = df["Low"].astype(float) if "Low" in df else close
    volume = df["Volume"].fillna(0).astype(float) if "Volume" in df else pd.Series(0, index=df.index)

    df["EMA9"] = close.ewm(span=9, adjust=False).mean()
    df["EMA21"] = close.ewm(span=21, adjust=False).mean()
    df["SMA20"] = close.rolling(20).mean()
    df["SMA50"] = close.rolling(50).mean()
    df["RSI14"] = calculate_rsi(close, 14)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()

    std20 = close.rolling(20).std()
    df["BB_UPPER"] = df["SMA20"] + (2 * std20)
    df["BB_LOWER"] = df["SMA20"] - (2 * std20)

    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else last
    five_days_ago = df.iloc[-6] if len(df) > 6 else df.iloc[0]

    gunluk_degisim = ((last["Close"] - prev["Close"]) / prev["Close"]) * 100 if prev["Close"] else 0.0
    bes_gunluk_degisim = ((last["Close"] - five_days_ago["Close"]) / five_days_ago["Close"]) * 100 if five_days_ago["Close"] else 0.0

    ema_kesisim = "YOK"
    if len(df) >= 2:
        prev_diff = prev["EMA9"] - prev["EMA21"]
        now_diff = last["EMA9"] - last["EMA21"]
        if prev_diff <= 0 < now_diff:
            ema_kesisim = "YUKARI"
        elif prev_diff >= 0 > now_diff:
            ema_kesisim = "ASAGI"

    son_20_yuksek = float(high.tail(20).max())
    son_20_dusuk = float(low.tail(20).min())
    ort_hacim_20 = float(volume.tail(20).mean()) if not volume.tail(20).isna().all() else 0.0

    return {
        "sembol": clean_code,
        "son_fiyat": round(float(last["Close"]), 2),
        "gunluk_degisim_yuzde": round(float(gunluk_degisim), 2),
        "bes_gunluk_degisim_yuzde": round(float(bes_gunluk_degisim), 2),
        "rsi14": round(float(last["RSI14"]), 2) if pd.notna(last["RSI14"]) else 50.0,
        "ema9": round(float(last["EMA9"]), 2),
        "ema21": round(float(last["EMA21"]), 2),
        "ema_kesisim": ema_kesisim,
        "sma20": round(float(last["SMA20"]), 2) if pd.notna(last["SMA20"]) else None,
        "sma50": round(float(last["SMA50"]), 2) if pd.notna(last["SMA50"]) else None,
        "macd": round(float(last["MACD"]), 3) if pd.notna(last["MACD"]) else 0.0,
        "macd_sinyal": round(float(last["MACD_SIGNAL"]), 3) if pd.notna(last["MACD_SIGNAL"]) else 0.0,
        "bb_ust": round(float(last["BB_UPPER"]), 2) if pd.notna(last["BB_UPPER"]) else None,
        "bb_alt": round(float(last["BB_LOWER"]), 2) if pd.notna(last["BB_LOWER"]) else None,
        "son_20g_direnc": round(son_20_yuksek, 2),
        "son_20g_destek": round(son_20_dusuk, 2),
        "hacim": int(last["Volume"]) if pd.notna(last["Volume"]) else 0,
        "ort_hacim_20": int(ort_hacim_20),
        "bist100_ozet": bist100_ozet,
    }


def get_bist_snapshot(symbol: str, period: str = "3mo", interval: str = "1d", include_index: bool = True) -> dict:
    """Coin için güncel TL fiyatını ve teknik göstergeleri getirir."""
    clean_code = symbol.strip().upper().replace(".IS", "").replace("-USD", "").replace("-TRY", "")
    yf_symbol = normalize_bist_symbol(clean_code)
    usd_try = _get_usd_try_rate()
    binance_live = _fetch_binance_try_prices()

    df = _fetch_yahoo_chart_df(yf_symbol, range_str=period, interval=interval)
    if not df.empty:
        for col in ("Open", "High", "Low", "Close"):
            if col in df:
                df[col] = df[col].astype(float) * usd_try
        if clean_code in binance_live and binance_live[clean_code]["fiyat"] > 0:
            df.iloc[-1, df.columns.get_loc("Close")] = binance_live[clean_code]["fiyat"]
    elif clean_code in binance_live:
        f = binance_live[clean_code]["fiyat"]
        d = binance_live[clean_code]["degisim"]
        idx = pd.date_range(end=pd.Timestamp.today(), periods=25, freq="D")
        df = pd.DataFrame({"Open": f, "High": f * 1.03, "Low": f * 0.97, "Close": f, "Volume": 1000000}, index=idx)
        snap = _build_snapshot_from_df(clean_code, df, bist100_ozet="Kripto Canlı")
        snap["gunluk_degisim_yuzde"] = round(d, 2)
        return snap
    else:
        raise ValueError(f"{clean_code} için canlı coin verisi alınamadı.")

    piyasa_ozet = "7/24 Kripto"
    if include_index and "BTC" in binance_live:
        btc = binance_live["BTC"]
        piyasa_ozet = f"BTC ₺{btc['fiyat']:,.0f} (24s: %{btc['degisim']:+.2f})"

    snap = _build_snapshot_from_df(clean_code, df, bist100_ozet=piyasa_ozet)
    if clean_code in binance_live:
        snap["gunluk_degisim_yuzde"] = round(binance_live[clean_code]["degisim"], 2)
    return snap


def score_bist_candidate(snap: dict, budget_tl: float = 500.0, stop_loss_pct: float = 3.0) -> dict:
    fiyat = snap["son_fiyat"]
    # Coinlerde kesirli alım mümkündür (minimum 10 TL işlem tutarı)
    alinabilir_miktar = round(budget_tl / fiyat, 6) if fiyat > 0 and budget_tl >= 10.0 else 0.0
    if alinabilir_miktar >= 10:
        alinabilir_miktar = round(alinabilir_miktar, 2)
    butceye_uygun = alinabilir_miktar > 0 and budget_tl >= 10.0

    puan = 50
    rsi = snap.get("rsi14")
    if rsi is not None:
        if 30 <= rsi <= 48:
            puan += 20
        elif 48 < rsi <= 60:
            puan += 12
        elif rsi > 72:
            puan -= 18

    if snap.get("ema_kesisim") == "YUKARI":
        puan += 20
    elif snap.get("ema9", 0) > snap.get("ema21", 0):
        puan += 10
    elif snap.get("ema_kesisim") == "ASAGI":
        puan -= 12

    if snap.get("macd") is not None and snap.get("macd_sinyal") is not None:
        if snap["macd"] > snap["macd_sinyal"]:
            puan += 10

    if snap.get("ort_hacim_20", 0) > 0 and snap.get("hacim", 0) > snap["ort_hacim_20"]:
        puan += 5

    # %10+ yukarı potansiyeli olan coinlere ekstra kârlılık puanı
    direnc = snap.get("son_20g_direnc", fiyat)
    pot_pct = ((direnc - fiyat) / fiyat) * 100.0 if fiyat > 0 and direnc > fiyat else 0.0
    if pot_pct >= 10.0:
        puan += 8

    puan = max(0, min(100, puan))
    stop_fiyat = round(fiyat * (1 - stop_loss_pct / 100.0), 4 if fiyat < 10 else 2)
    fiyat_fmt = round(fiyat, 4 if fiyat < 10 else 2)

    return {
        "Hisse": snap["sembol"],
        "Fiyat (TL)": fiyat_fmt,
        "Günlük (%)": snap["gunluk_degisim_yuzde"],
        "RSI(14)": rsi,
        "EMA9/21": snap["ema_kesisim"] if snap["ema_kesisim"] != "YOK" else ("Üstünde" if snap["ema9"] > snap["ema21"] else "Altında"),
        "Bütçeye Uygun": "Evet" if butceye_uygun else "Hayır (Min 10 TL)",
        "Alınabilir Lot": alinabilir_miktar,
        "Toplam Tutar (TL)": round(alinabilir_miktar * fiyat, 2),
        "%3 Stop-Loss (TL)": stop_fiyat,
        "Potansiyel (%)": round(pot_pct, 1),
        "Teknik Puan": puan,
    }


def scan_bist_watchlist(symbols: list, budget_tl: float = 500.0, stop_loss_pct: float = 3.0) -> pd.DataFrame:
    """Tüm coinleri paralel tarar; teknik puan ve kâr potansiyeline göre en kârlı coinleri sıralar."""
    temiz_kodlar = [s.strip().upper().replace(".IS", "").replace("-USD", "").replace("-TRY", "") for s in symbols if s.strip()]
    if not temiz_kodlar:
        return pd.DataFrame()

    usd_try = _get_usd_try_rate()
    binance_live = _fetch_binance_try_prices()
    sonuclar = []

    def _worker(kod: str):
        df = _fetch_yahoo_chart_df(f"{kod}-USD", range_str="3mo", interval="1d")
        if not df.empty:
            for col in ("Open", "High", "Low", "Close"):
                if col in df:
                    df[col] = df[col].astype(float) * usd_try
            if kod in binance_live and binance_live[kod]["fiyat"] > 0:
                df.iloc[-1, df.columns.get_loc("Close")] = binance_live[kod]["fiyat"]
            snap = _build_snapshot_from_df(kod, df)
            if kod in binance_live:
                snap["gunluk_degisim_yuzde"] = round(binance_live[kod]["degisim"], 2)
            return score_bist_candidate(snap, budget_tl=budget_tl, stop_loss_pct=stop_loss_pct)
        elif kod in binance_live:
            f = binance_live[kod]["fiyat"]
            d = binance_live[kod]["degisim"]
            alinabilir = round(budget_tl / f, 6) if f > 0 and budget_tl >= 10.0 else 0.0
            if alinabilir >= 10:
                alinabilir = round(alinabilir, 2)
            return {
                "Hisse": kod,
                "Fiyat (TL)": round(f, 4 if f < 10 else 2),
                "Günlük (%)": round(d, 2),
                "RSI(14)": 50.0,
                "EMA9/21": "Kripto Canlı",
                "Bütçeye Uygun": "Evet" if alinabilir > 0 else "Hayır (Min 10 TL)",
                "Alınabilir Lot": alinabilir,
                "Toplam Tutar (TL)": round(alinabilir * f, 2),
                "%3 Stop-Loss (TL)": round(f * (1 - stop_loss_pct / 100.0), 4 if f < 10 else 2),
                "Potansiyel (%)": 10.0,
                "Teknik Puan": 70 if d >= 0 else 58,
            }
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(_worker, k): k for k in temiz_kodlar}
        for fut in as_completed(futures):
            try:
                res = fut.result()
                if res is not None:
                    sonuclar.append(res)
            except Exception:
                continue

    if not sonuclar:
        return pd.DataFrame()

    df = pd.DataFrame(sonuclar)
    df = df.sort_values(by=["Bütçeye Uygun", "Teknik Puan", "Potansiyel (%)"], ascending=[True, False, False]).reset_index(drop=True)
    return df


def _fetch_yahoo_realtime_quote(yf_symbol: str) -> tuple[float | None, float, float]:
    """Hafif 1d/1d sorgusuyla anlık tik fiyatını çeker (düşük ağ ve CPU kullanımı)."""
    for host in ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]:
        url = f"https://{host}/v8/finance/chart/{yf_symbol}?range=2d&interval=1d"
        try:
            resp = _SESSION.get(url, headers=HEADERS, timeout=4)
            if resp.status_code != 200:
                continue
            data = resp.json()
            result = (data.get("chart") or {}).get("result")
            if not result:
                continue
            r0 = result[0]
            meta = r0.get("meta") or {}
            son = meta.get("regularMarketPrice")
            once = meta.get("chartPreviousClose") or meta.get("previousClose")

            if son is None:
                closes = [c for c in (((r0.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []) if c is not None]
                if closes:
                    son = closes[-1]
                    if once is None and len(closes) >= 2:
                        once = closes[0]

            if son is not None:
                son_f = float(son)
                once_f = float(once) if once else son_f
                fark = son_f - once_f
                deg = (fark / once_f) * 100 if once_f else 0.0
                return son_f, fark, deg
        except Exception:
            continue
    return None, 0.0, 0.0


def get_live_market_overview() -> dict:
    """Dolar, Euro, Gram Altın, Gram Gümüş ve BIST 100 verilerini hafif paralel isteklerle getirir."""
    sonuc = {
        "dolar": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
        "euro": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
        "altin_gr": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
        "gumus_gr": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
        "bist100": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
        "guncelleme": datetime.now().strftime("%H:%M:%S"),
    }

    symbols = {
        "usd": "TRY=X",
        "eur": "EURTRY=X",
        "xau": "GC=F",
        "xag": "SI=F",
        "xu": "BTC-USD",
    }
    quotes = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(_fetch_yahoo_realtime_quote, sym): key for key, sym in symbols.items()}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                quotes[key] = fut.result()
            except Exception:
                quotes[key] = (None, 0.0, 0.0)

    usd_try, usd_fark, usd_deg = quotes.get("usd", (None, 0.0, 0.0))
    eur_try, eur_fark, eur_deg = quotes.get("eur", (None, 0.0, 0.0))
    xau_ons, xau_fark, xau_deg = quotes.get("xau", (None, 0.0, 0.0))
    xag_ons, xag_fark, xag_deg = quotes.get("xag", (None, 0.0, 0.0))
    xu_son, xu_fark, xu_deg = quotes.get("xu", (None, 0.0, 0.0))

    if not usd_try or not eur_try:
        try:
            r = _SESSION.get("https://open.er-api.com/v6/latest/USD", headers=HEADERS, timeout=4).json()
            rates = r.get("rates") or {}
            if not usd_try and rates.get("TRY"):
                usd_try = float(rates["TRY"])
            if not eur_try and rates.get("TRY") and rates.get("EUR"):
                eur_try = float(rates["TRY"]) / float(rates["EUR"])
        except Exception:
            pass

    if not xau_ons:
        try:
            r = _SESSION.get("https://api.gold-api.com/price/XAU", headers=HEADERS, timeout=4).json()
            if r.get("price"):
                xau_ons = float(r["price"])
        except Exception:
            pass
    if not xag_ons:
        try:
            r = _SESSION.get("https://api.gold-api.com/price/XAG", headers=HEADERS, timeout=4).json()
            if r.get("price"):
                xag_ons = float(r["price"])
        except Exception:
            pass

    if xu_son and usd_try:
        xu_son = xu_son * usd_try
        xu_fark = xu_fark * usd_try
    elif not xu_son:
        b_live = _fetch_binance_try_prices()
        if "BTC" in b_live:
            xu_son = b_live["BTC"]["fiyat"]
            xu_deg = b_live["BTC"]["degisim"]
            xu_fark = xu_son * (xu_deg / 100.0) if xu_deg else 0.0

    if usd_try:
        sonuc["dolar"] = {"fiyat": round(usd_try, 4), "fark": round(usd_fark, 4), "degisim": round(usd_deg, 2)}
    if eur_try:
        sonuc["euro"] = {"fiyat": round(eur_try, 4), "fark": round(eur_fark, 4), "degisim": round(eur_deg, 2)}
    if xau_ons and usd_try:
        altin_fiyat = (xau_ons * usd_try) / 31.1034768
        altin_deg = xau_deg + usd_deg
        altin_fark = altin_fiyat * (altin_deg / 100.0)
        sonuc["altin_gr"] = {"fiyat": round(altin_fiyat, 2), "fark": round(altin_fark, 2), "degisim": round(altin_deg, 2)}
    if xag_ons and usd_try:
        gumus_fiyat = (xag_ons * usd_try) / 31.1034768
        gumus_deg = xag_deg + usd_deg
        gumus_fark = gumus_fiyat * (gumus_deg / 100.0)
        sonuc["gumus_gr"] = {"fiyat": round(gumus_fiyat, 2), "fark": round(gumus_fark, 2), "degisim": round(gumus_deg, 2)}
    if xu_son:
        sonuc["bist100"] = {"fiyat": round(xu_son, 2), "fark": round(xu_fark, 2), "degisim": round(xu_deg, 2)}

    return sonuc


class MarketStreamWorker:
    """Piyasa verilerini arka planda düşük CPU kullanımıyla günceller."""

    def __init__(self, interval_sec: float = 8.0):
        self._interval = interval_sec
        self._lock = threading.Lock()
        self._latest = {
            "dolar": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
            "euro": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
            "altin_gr": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
            "gumus_gr": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
            "bist100": {"fiyat": None, "fark": 0.0, "degisim": 0.0},
            "guncelleme": "Yükleniyor...",
        }
        self._running = False
        self._thread = None

    def set_interval(self, interval_sec: float) -> None:
        self._interval = max(3.0, float(interval_sec))

    def start(self):
        if self._running and self._thread and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    def _loop(self):
        while self._running:
            try:
                yeni = get_live_market_overview()
                if any(yeni[k].get("fiyat") for k in ["dolar", "euro", "altin_gr", "gumus_gr", "bist100"]):
                    with self._lock:
                        self._latest = yeni
            except Exception:
                pass
            # Uyku sırasında stop() veya interval değişimine hızlı tepki
            slept = 0.0
            while self._running and slept < self._interval:
                time.sleep(0.5)
                slept += 0.5

    def get_latest(self) -> dict:
        self.start()
        with self._lock:
            return dict(self._latest)
