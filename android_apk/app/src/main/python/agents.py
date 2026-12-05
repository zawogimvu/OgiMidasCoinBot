from datetime import datetime

from midas_atlas import calc_net_pnl, get_tradable_cash_tl


def run_six_agents_council(
    ajanlar: list,
    snapshot: dict,
    portfoy: dict,
    risk: dict,
    top_candidates: list | None = None,
    all_candidates: list | None = None,
    held_summaries: list | None = None,
    teknik_puan: int | None = None,
) -> tuple[list[dict], dict]:
    """6 yerleşik kripto ajanı: %10 kâr marjı, %3 stop-loss, günlük 3.000 TL hedef ve %50 kâr koruma kuralıyla karar verir."""
    sembol = snapshot["sembol"]
    fiyat = float(snapshot["son_fiyat"])
    rsi = snapshot.get("rsi14", 50.0)
    ema9 = snapshot.get("ema9", fiyat)
    ema21 = snapshot.get("ema21", fiyat)
    ema_kesisim = snapshot.get("ema_kesisim", "YOK")
    sma20 = snapshot.get("sma20")
    sma50 = snapshot.get("sma50")
    macd = snapshot.get("macd", 0.0)
    macd_sinyal = snapshot.get("macd_sinyal", 0.0)
    bb_alt = snapshot.get("bb_alt")
    bb_ust = snapshot.get("bb_ust")
    destek = snapshot.get("son_20g_destek", round(fiyat * 0.94, 4 if fiyat < 10 else 2))
    direnc = snapshot.get("son_20g_direnc", round(fiyat * 1.12, 4 if fiyat < 10 else 2))
    degisim = snapshot.get("gunluk_degisim_yuzde", 0.0)
    bes_gun_deg = snapshot.get("bes_gunluk_degisim_yuzde", 0.0)
    hacim = snapshot.get("hacim", 0)
    ort_hacim = snapshot.get("ort_hacim_20", 0)
    piyasa_ozet = snapshot.get("bist100_ozet", "7/24 Kripto")

    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    nakit = get_tradable_cash_tl(portfoy)
    gunluk_kar = float(portfoy.get("gunluk_gerceklesen_kar_tl", 0.0))
    gunluk_hedef = float(risk.get("gunluk_kar_hedefi_tl", 3000.0))
    kalan_borc = max(0.0, round(gunluk_hedef - gunluk_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    bakiye_son_teyit = portfoy.get("bakiye_son_teyit", "")
    teyit_bilgi = f"{bakiye_kaynak}, {bakiye_son_teyit}" if bakiye_son_teyit else bakiye_kaynak
    acik_emirler = portfoy.get("acik_emirler", []) or []
    bloke_tl = sum(float(e.get("tutar_tl", 0.0) or 0.0) for e in acik_emirler)
    bloke_bilgi = (
        f" (Bekleyen {len(acik_emirler)} emirde ~{bloke_tl:,.2f} TL bloke)"
        if acik_emirler
        else ""
    )

    pozisyonlar = portfoy.get("pozisyonlar", {})
    poz = pozisyonlar.get(sembol, {"lot": 0, "maliyet": 0.0})
    eldeki_lot = float(poz.get("lot", 0))
    eldeki_maliyet = float(poz.get("maliyet", 0.0))

    max_islem_tl = float(risk.get("max_islem_tl", 500.0))
    max_tek_hisse_pct = float(risk.get("max_tek_hisse_yuzde", 35.0))
    min_puan = int(risk.get("min_teknik_puan", 65))
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 3.0))
    min_tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 5.0))
    koruma_pct = float(risk.get("kar_koruma_yuzde", 50.0))
    kom_pct = float(risk.get("komisyon_yuzde", 0.20))
    iz_suren = bool(risk.get("iz_suren_stop_aktif", True))

    # --- 1. RİSK VE OLUMSUZ YÖNLERİN ÖNCELİKLİ TESPİTİ ---
    olumsuzlar = []
    if rsi > 68:
        olumsuzlar.append(f"RSI({rsi}) aşırı alım bölgesinde, kâr realizasyonu gelebilir")
    if ema9 < ema21:
        olumsuzlar.append(f"EMA9({ema9}) < EMA21({ema21}), kısa vadeli kripto trendi zayıf")
    if macd < macd_sinyal:
        olumsuzlar.append(f"MACD({macd}) < Sinyal({macd_sinyal}), satıcı baskısı sürüyor")
    if direnc > 0 and fiyat > 0 and ((direnc - fiyat) / fiyat) * 100 < 2.0:
        olumsuzlar.append(f"Fiyat 20G dirence ({direnc} TL) çok yakın, %5 marj için kırılım şart")
    if ort_hacim > 0 and hacim < ort_hacim * 0.80:
        olumsuzlar.append("Hacim 20 günlük ortalamanın altında")
    if not olumsuzlar:
        olumsuzlar.append("Teknik yapı temiz, 7/24 kripto volatilitesi izleniyor")

    # --- 2. GÜÇLÜ YÖNLER ---
    iyiler = []
    if ema9 > ema21 or ema_kesisim == "YUKARI":
        iyiler.append(f"EMA9({ema9}) > EMA21({ema21}) yükseliş ivmesi")
    if macd > macd_sinyal:
        iyiler.append(f"MACD({macd}) > Sinyal({macd_sinyal}) alıcı momentumu")
    if 30 <= rsi <= 60:
        iyiler.append(f"RSI({rsi}) kâr atağı için ideal bölgede")
    if ort_hacim > 0 and hacim >= ort_hacim:
        iyiler.append("Hacim ortalamanın üzerinde")
    if destek > 0 and fiyat > 0 and ((fiyat - destek) / fiyat) * 100 <= 5.0:
        iyiler.append(f"Destek ({destek} TL) bölgesine yakın güçlü dip")
    if not iyiler:
        iyiler.append(f"Direnç ({direnc} TL) bölgesine tepki potansiyeli var")

    potansiyel_yukari = ((direnc - fiyat) / fiyat) * 100 if fiyat > 0 and direnc > fiyat else min_tp_pct
    dinamik_hedef_yuzde = round(max(min_tp_pct, min(18.0, potansiyel_yukari)), 2)

    # --- RİSK ÖNCELİKLİ & ÇEŞİTLENDİRMELİ COİN KARAR MANTIĞI ---
    karar = "BEKLE"
    lot = 0.0
    gerekce = ""
    hisse_butce_tavan = min(nakit, max_islem_tl) if max_islem_tl > 0 else nakit
    bolunmus_butce = round(min(hisse_butce_tavan, nakit * (max_tek_hisse_pct / 100.0)), 2)
    etkin_butce = bolunmus_butce if nakit >= 30.0 else nakit

    if eldeki_lot > 0 and eldeki_maliyet > 0:
        pnl = calc_net_pnl(eldeki_maliyet, fiyat, eldeki_lot, kom_pct)
        kar_zarar_pct = pnl["net_kar_pct"]
        if kar_zarar_pct >= min_tp_pct:
            karar = "SAT"
            lot = eldeki_lot
            gerekce = f"Eldeki {sembol} komisyon (%{kom_pct*2:.2f} gidiş-dönüş) düşülmüş net +%{kar_zarar_pct:.2f} (₺{pnl['net_kar_tl']:+,.2f}) ile %{min_tp_pct:.0f} kâr hedefine ulaştı (Kârın %{koruma_pct:.0f}'si korunacak)."
        elif kar_zarar_pct <= -sl_pct:
            karar = "SAT"
            lot = eldeki_lot
            gerekce = f"Eldeki {sembol} komisyon dahil net %{kar_zarar_pct:.2f} (₺{pnl['net_kar_tl']:+,.2f}) ile -%{sl_pct} Stop-Loss sınırına geldi; zarar kesiliyor."
        else:
            karar = "BEKLE"
            gerekce = f"Eldeki {sembol} komisyon dahil net %{kar_zarar_pct:+.2f} (Komisyon: ₺{pnl['komisyon_tl']:.2f}) ile izleniyor (Hedef +%{min_tp_pct:.0f} / Stop -%{sl_pct:.0f})."
    else:
        hedef_lot = round(etkin_butce / fiyat, 6) if fiyat > 0 and etkin_butce >= 10.0 else 0.0
        if hedef_lot >= 10:
            hedef_lot = round(hedef_lot, 2)

        puan_ok = True if teknik_puan is None else (teknik_puan >= min_puan)
        ciddi_risk_sayisi = len([o for o in olumsuzlar if "Teknik yapı temiz" not in o])

        if nakit < 10.0 or hedef_lot <= 0:
            karar = "BEKLE"
            lot = 0.0
            gerekce = f"Aktif trade bakiyesi ({nakit:.2f} TL; Korunan kasa: {korunan_kasa:.2f} TL) minimum 10 TL coin işlemi için yetersiz."
        elif not puan_ok:
            karar = "BEKLE"
            lot = 0.0
            gerekce = f"RİSK VETO: {sembol} teknik puanı ({teknik_puan}) minimum eşik ({min_puan}) altında; daha kârlı coin bekleniyor."
        elif ciddi_risk_sayisi >= 2 or rsi > 68:
            karar = "BEKLE"
            lot = 0.0
            gerekce = f"RİSK VETO: {sembol} için {ciddi_risk_sayisi} teknik risk / RSI={rsi} tespit edildi; güvenli giriş bekleniyor."
        else:
            karar = "AL"
            lot = hedef_lot
            ayrilan_tutar = round(lot * fiyat, 2)
            kalan_nakit = round(nakit - ayrilan_tutar, 2)
            gerekce = (
                f"Risk dağıtımı uygulandı: Tüm para tek coine basılmadı! Aktif trade bakiyesinin ({nakit:.2f} TL) "
                f"%{max_tek_hisse_pct:.0f} tavanıyla {lot} adet {sembol} ({ayrilan_tutar:.2f} TL) ayrıldı; "
                f"diğer coin fırsatları için {kalan_nakit:.2f} TL yedek bırakıldı."
            )

    prec = 4 if fiyat < 10 else 2
    stop_loss = round(fiyat * (1 - sl_pct / 100.0), prec)
    take_profit = round(fiyat * (1 + dinamik_hedef_yuzde / 100.0), prec)

    havuz = all_candidates or top_candidates or []
    diger_adaylar = [c for c in havuz if str(c.get("Hisse", "")).upper() != sembol]
    uygun_diger = [c for c in diger_adaylar if c.get("Bütçeye Uygun") == "Evet"][:4]

    aday_tartisma = ""
    if uygun_diger:
        parca = ", ".join(
            f"{c['Hisse']} (₺{c['Fiyat (TL)']}, Puan: {c['Teknik Puan']}, Pot: +%{c.get('Potansiyel (%)', 10)})"
            for c in uygun_diger
        )
        aday_tartisma = f" Diğer kârlı coin adayları: {parca}."

    portfoy_metin = ""
    if held_summaries:
        portfoy_metin = " Eldeki coinler: " + " | ".join(held_summaries) + "."
    elif pozisyonlar:
        aktif_p = [f"{k} ({v['lot']} adet @ {v['maliyet']} TL)" for k, v in pozisyonlar.items() if float(v.get("lot", 0)) > 0]
        if aktif_p:
            portfoy_metin = " Eldeki coinler: " + ", ".join(aktif_p) + "."

    if top_candidates and len(top_candidates) >= 2:
        c1, c2 = top_candidates[0], top_candidates[1]
        ozel_tahmin = (
            f"Çeşitlendirme için **{c1['Hisse']}** (₺{c1['Fiyat (TL)']}, Puan: {c1['Teknik Puan']}) yanında "
            f"kalan nakitle **{c2['Hisse']}** (₺{c2['Fiyat (TL)']}, Puan: {c2['Teknik Puan']}) da takip ediliyor."
        )
    else:
        ozel_tahmin = (
            f"**{sembol}** için **%{min_tp_pct:.0f}** kâr hedefi **{take_profit} TL (+%{dinamik_hedef_yuzde})**, "
            f"%3 stop-loss **{stop_loss} TL (-%{sl_pct})**."
        )

    sma_txt = f"SMA20={sma20}, SMA50={sma50}" if sma20 and sma50 else "SMA verisi oluşuyor"
    bb_txt = f"Bollinger=[{bb_alt} - {bb_ust} TL]" if bb_alt and bb_ust else ""
    hacim_oran = round((hacim / ort_hacim), 2) if ort_hacim > 0 else 1.0

    saat_str = datetime.now().strftime("%H:%M:%S")
    sohbet = [
        {
            "saat": saat_str,
            "ajan_ad": "1. Kripto Temel & Piyasa Analisti",
            "mesaj": (
                f"Piyasa: **{piyasa_ozet}**. Tüm coinler taranıyor; öne çıkan **{sembol}** (₺{fiyat}) için "
                f"riskler: **{' ; '.join(olumsuzlar)}**.{aday_tartisma}"
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "2. Kripto Teknik Analiz Uzmanı",
            "mesaj": (
                f"**{sembol}** teknik görünüm: RSI(14)=**{rsi}**, EMA9=**{ema9}** / EMA21=**{ema21}** ({ema_kesisim}), "
                f"MACD=**{macd}** (Sinyal: {macd_sinyal}), {sma_txt} {bb_txt}. "
                f"Destek=**{destek} TL**, Direnç=**{direnc} TL**. Güçlü yönler: **{' ; '.join(iyiler)}**."
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "3. Kripto Momentum & Duygu Analisti",
            "mesaj": (
                f"**{sembol}** 24s **%{degisim:+.2f}**, 5G **%{bes_gun_deg:+.2f}**; hacim ortalamanın **{hacim_oran}x** katı. "
                + (
                    f"Radarımızdaki diğer coinler: **{uygun_diger[0]['Hisse']}** (%{uygun_diger[0].get('Günlük (%)', 0):+.2f}) "
                    f"ve **{uygun_diger[1]['Hisse']}** (%{uygun_diger[1].get('Günlük (%)', 0):+.2f})."
                    if len(uygun_diger) >= 2
                    else "7/24 likit kripto piyasasında işleme uygun."
                )
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "4. Kâr Marjı & Strateji Ajanı",
            "mesaj": (
                f"Günlük **₺{gunluk_hedef:,.0f}** kâr hedefi için bugünkü borcumuz: **₺{kalan_borc:,.2f}** (Kazanılan: ₺{gunluk_kar:,.2f}). "
                f"**{sembol}** hedef marjı **+%{dinamik_hedef_yuzde}** (**{take_profit} TL**). İz Süren Stop: **{'Aktif' if iz_suren else 'Kapalı'}**.{portfoy_metin} "
                f"Strateji: **{karar}**."
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "5. Risk & Kasa Koruma Denetçisi (%3 SL / %50 Koruma)",
            "mesaj": (
                f"Toplam Nakit: **₺{toplam_nakit:,.2f}** | Korunan Kâr Kasası (%50): **₺{korunan_kasa:,.2f}** | "
                f"Aktif Trade Bakiyesi: **₺{nakit:,.2f}** (*{teyit_bilgi}*){bloke_bilgi}. "
                f"Tek coin tavanı: **%{max_tek_hisse_pct:.0f}**, Eldeki {sembol}: **{eldeki_lot} adet**. "
                f"İşlem: **{lot} adet**, Stop-Loss: **{stop_loss} TL (-%{sl_pct})**. {gerekce}"
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "6. Baş Koordinatör (Konsensüs & Tahmin)",
            "mesaj": (
                f"Konsey kararı: **{sembol} → {karar}** ({lot} adet @ {fiyat} TL). "
                f"Günlük kalan hedef borcu: **₺{kalan_borc:,.2f}**.\n\n"
                f"💡 **Tahminimiz:** {ozel_tahmin}"
            ),
        },
    ]

    karar_json = {
        "karar": karar,
        "lot": float(lot),
        "fiyat": float(fiyat),
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
        "dinamik_hedef_yuzde": float(dinamik_hedef_yuzde),
        "guven_skoru": 85 if karar in ["AL", "SAT"] else 68,
        "gerekce": gerekce,
        "ozel_tahmin": ozel_tahmin,
    }
    return sohbet, karar_json


def analyze_held_positions_council(
    held_snapshots: list[dict],
    portfoy: dict,
    risk: dict,
    top_scan: list[dict] | None = None,
) -> list[dict]:
    """Giriş yapıldığında önce elimizdeki coinleri tarar, bakiye/kâr hedefi/koruma durumunu teyit eder."""
    saat = datetime.now().strftime("%H:%M:%S")
    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    aktif_trade = get_tradable_cash_tl(portfoy)
    gunluk_kar = float(portfoy.get("gunluk_gerceklesen_kar_tl", 0.0))
    gunluk_hedef = float(risk.get("gunluk_kar_hedefi_tl", 3000.0))
    kalan_borc = max(0.0, round(gunluk_hedef - gunluk_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    acik_emirler = portfoy.get("acik_emirler", []) or []
    bloke_tl = sum(float(e.get("tutar_tl", 0.0) or 0.0) for e in acik_emirler)
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 3.0))
    tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 5.0))

    bekleyen_txt = (
        "Bekleyen açık emirler: " + ", ".join(
            f"{e.get('sembol')} {e.get('yon')} {e.get('adet')} adet @ {e.get('fiyat')} TL" for e in acik_emirler
        ) + f" (Toplam bloke: ~{bloke_tl:,.2f} TL)."
        if acik_emirler
        else "Midas'ta bekleyen açık emir bulunmuyor."
    )

    if not held_snapshots:
        aday_txt = ""
        if top_scan:
            aday_txt = " Öne çıkan kârlı coinler: " + ", ".join(
                f"{r.get('Hisse')} (₺{r.get('Fiyat (TL)')}, Puan: {r.get('Teknik Puan')})" for r in top_scan[:4]
            ) + "."
        return [
            {
                "saat": saat,
                "ajan_ad": "5. Risk & Kasa Koruma Denetçisi (Açılış Teyidi)",
                "mesaj": (
                    f"Midas oturumu aktif. Toplam Nakit: **₺{toplam_nakit:,.2f}** (*{bakiye_kaynak}*), "
                    f"Korunan Kâr Kasası (%50): **₺{korunan_kasa:,.2f}**, Aktif Trade Bakiyesi: **₺{aktif_trade:,.2f}**. "
                    f"{bekleyen_txt} Eldeki açık coin pozisyonu: **0**."
                ),
            },
            {
                "saat": saat,
                "ajan_ad": "6. Baş Koordinatör (Günlük ₺3.000 Borç Takibi)",
                "mesaj": (
                    f"6 ajan 7/24 coin nöbetinde! Bugünkü kâr hedefi: **₺{gunluk_hedef:,.0f}** "
                    f"(Kalan borç: **₺{kalan_borc:,.2f}**). Kâr marjı **+%{tp_pct:.0f}**, stop-loss **-%3**.{aday_txt}"
                ),
            },
        ]

    satirlar = []
    aksiyon_gereken = []
    for item in held_snapshots:
        kod = item["sembol"]
        lot = item["lot"]
        mal = item["maliyet"]
        guncel = item["guncel_fiyat"]
        kom_pct = float(risk.get("komisyon_yuzde", 0.20))
        pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz = pnl["net_kar_pct"]
        rsi = item.get("rsi14", 50.0)
        satirlar.append(
            f"**{kod}** ({lot} adet, maliyet {mal} → güncel {guncel} TL, Komisyon Dahil Net K/Z: **%{kz:+.2f}** / ₺{pnl['net_kar_tl']:+,.2f}, RSI: {rsi})"
        )
        if kz >= tp_pct:
            aksiyon_gereken.append(f"{kod} +%{tp_pct:.0f} kâr hedefine ulaştı -> SAT")
        elif kz <= -sl_pct:
            aksiyon_gereken.append(f"{kod} -%3 Stop-Loss sınırında -> SAT")
        else:
            aksiyon_gereken.append(f"{kod} izlemede (Hedef: +%{tp_pct:.0f} / Stop: -%{sl_pct:.0f})")

    return [
        {
            "saat": saat,
            "ajan_ad": "1. & 2. Kripto Analiz (Eldeki Coinler)",
            "mesaj": "Eldeki coinler tarandı: " + " | ".join(satirlar),
        },
        {
            "saat": saat,
            "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
            "mesaj": (
                f"Aktif Trade Bakiyesi: **₺{aktif_trade:,.2f}** | Korunan Kâr (%50): **₺{korunan_kasa:,.2f}** | "
                f"Günlük Kalan Borç: **₺{kalan_borc:,.2f}**. {bekleyen_txt}"
            ),
        },
        {
            "saat": saat,
            "ajan_ad": "6. Baş Koordinatör (Portföy Özeti)",
            "mesaj": "Ajanlar eldeki coinleri değerlendirdi: " + " ; ".join(aksiyon_gereken) + ".",
        },
    ]


def handle_patron_message(
    mesaj: str,
    portfoy: dict,
    risk: dict,
    izleme_listesi: list,
    snapshot: dict | None = None,
    tarama_ozet: list | None = None,
) -> dict:
    """Patronun (kullanıcının) verdiği coin emirlerini veya sorularını anlar; doğal yanıt ve aksiyon üretir."""
    import re as _re

    ham = (mesaj or "").strip()
    kucuk = ham.lower()
    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    nakit = get_tradable_cash_tl(portfoy)
    gunluk_kar = float(portfoy.get("gunluk_gerceklesen_kar_tl", 0.0))
    gunluk_hedef = float(risk.get("gunluk_kar_hedefi_tl", 3000.0))
    kalan_borc = max(0.0, round(gunluk_hedef - gunluk_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    bakiye_son_teyit = portfoy.get("bakiye_son_teyit", "")
    teyit_etiket = f"{bakiye_kaynak}, {bakiye_son_teyit}" if bakiye_son_teyit else bakiye_kaynak
    pozisyonlar = portfoy.get("pozisyonlar", {})
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 3.0))
    tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 5.0))

    sembol = None
    bilinen = {s.upper() for s in izleme_listesi} | {k.upper() for k in pozisyonlar.keys()}
    for tok in _re.findall(r"[A-Z0-9]{2,6}", ham.upper()):
        if tok in bilinen:
            sembol = tok
            break

    trade_words = {"al", "alalım", "alalim", "satın", "sat", "satalım", "satalim", "boz", "çık"}
    if not sembol and trade_words.intersection(_re.findall(r"\b\w+\b", kucuk)):
        return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emir için coin kodunu açıkça yazın (Örn: 'BTC al', 'SOL 2 adet al', 'ETH sat')."}]}
    if not sembol and snapshot:
        sembol = snapshot.get("sembol")

    m_lot = _re.search(r"(\d+(?:[.,]\d+)?)\s*(?:adet|lot|tane)", kucuk)
    istenen_lot = float(m_lot.group(1).replace(",", ".")) if m_lot else None
    if istenen_lot is not None and istenen_lot <= 0:
        return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emir miktarı sıfırdan büyük olmalı."}]}

    m_pct = _re.search(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", kucuk)
    pct_val = (m_pct.group(1) or m_pct.group(2)) if m_pct else None
    if pct_val is None:
        all_nums = _re.findall(r"\d+(?:[.,]\d+)?", kucuk)
        pct_val = all_nums[-1] if all_nums else None

    if ("kâr" in kucuk or "kar" in kucuk or "hedef" in kucuk) and ("yap" in kucuk or "olsun" in kucuk or "ayarla" in kucuk) and pct_val:
        yeni_tp = float(pct_val.replace(",", "."))
        return {
            "aksiyon": "AYAR_TP",
            "deger": yeni_tp,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Anlaşıldı Patron. Coin kâr hedefini **%{yeni_tp:.1f}** olarak güncelledim.",
            }],
        }

    if ("stop" in kucuk or "zarar" in kucuk) and ("yap" in kucuk or "olsun" in kucuk or "ayarla" in kucuk) and pct_val:
        yeni_sl = float(pct_val.replace(",", "."))
        return {
            "aksiyon": "AYAR_SL",
            "deger": yeni_sl,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
                "mesaj": f"Tamamdır Patron, zarar durdur (Stop-Loss) sınırını **-%{yeni_sl:.1f}** olarak ayarladım.",
            }],
        }

    if "otopilot" in kucuk and ("durdur" in kucuk or "kapat" in kucuk or "dur" in kucuk):
        return {
            "aksiyon": "OTOPILOT_DURDUR",
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emriniz üzerine otopilotu durdurdum Patron (arka plan coin analizi sürer).",
            }],
        }

    if "otopilot" in kucuk and ("başlat" in kucuk or "baslat" in kucuk or "aç" in kucuk or "ac" in kucuk):
        return {
            "aksiyon": "OTOPILOT_BASLAT",
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Otopilotu başlattım Patron! Bugünkü **₺{kalan_borc:,.2f}** borcumuzu kapatmak için en kârlı coinleri tarıyoruz.",
            }],
        }

    if any(w in kucuk.split() for w in ["al", "alalım", "alalim", "satın"]) and sembol:
        fiyat = float(snapshot["son_fiyat"]) if snapshot and snapshot.get("sembol") == sembol else None
        if fiyat is None:
            return {
                "aksiyon": "AL_EMRI",
                "sembol": sembol,
                "lot": istenen_lot,
                "yanitlar": [{
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "6. Baş Koordinatör",
                    "mesaj": f"Anlaşıldı Patron, **{sembol}** için canlı fiyatı ve aktif trade bakiyeni (**{nakit:,.2f} TL**) kontrol edip işlemi hazırlıyorum.",
                }],
            }
        maks_lot = round(nakit / fiyat, 6) if fiyat > 0 and nakit >= 10.0 else 0.0
        hedef_lot = istenen_lot if istenen_lot else round((nakit * 0.35) / fiyat, 6)
        if maks_lot <= 0 or (hedef_lot * fiyat) > nakit:
            return {
                "aksiyon": "YETERSIZ_BAKIYE",
                "sembol": sembol,
                "yanitlar": [{
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
                    "mesaj": (
                        f"Patron, aktif trade bakiyen **{nakit:,.2f} TL** (Korunan kâr: **{korunan_kasa:,.2f} TL**). "
                        f"Bu tutar istenen **{sembol}** alımı için yeterli değil."
                    ),
                }],
            }
        return {
            "aksiyon": "AL_EMRI",
            "sembol": sembol,
            "lot": hedef_lot,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Emredersiniz Patron! Aktif bakiyen (**{nakit:,.2f} TL**) uygun. **{sembol}** için **{hedef_lot} adet @ {fiyat} TL** alış emrini Midas'a gönderiyorum.",
            }],
        }

    if any(w in kucuk.split() for w in ["sat", "satalım", "satalim", "boz", "çık"]) and sembol:
        eldeki = pozisyonlar.get(sembol, {})
        eldeki_lot = float(eldeki.get("lot", 0))
        hedef_lot = istenen_lot if istenen_lot is not None else eldeki_lot
        if hedef_lot <= 0:
            return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                    "mesaj": f"Eldeki {sembol} pozisyonu 0 görünüyor; satış için pozitif miktar belirtin."}]}
        return {
            "aksiyon": "SAT_EMRI",
            "sembol": sembol,
            "lot": hedef_lot,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Tamamdır Patron, **{sembol}** için **{hedef_lot} adet** satış emrini Midas'a iletiyorum (kârın %{risk.get('kar_koruma_yuzde', 50):.0f}'si korunacak).",
            }],
        }

    yanitlar = []
    if snapshot:
        s = snapshot["sembol"]
        f = snapshot["son_fiyat"]
        rsi = snapshot.get("rsi14", 50.0)
        destek = snapshot.get("son_20g_destek", f)
        direnc = snapshot.get("son_20g_direnc", f)
        yanitlar.append({
            "saat": datetime.now().strftime("%H:%M:%S"),
            "ajan_ad": "2. Kripto Teknik Analist",
            "mesaj": (
                f"Patron, **{s}** şu an **₺{f}** seviyesinde. RSI({rsi}); "
                f"destek **₺{destek}**, direnç **₺{direnc}**."
            ),
        })

    poz_ozet = ", ".join(f"{k} ({v['lot']} adet @ {v['maliyet']} TL)" for k, v in pozisyonlar.items() if float(v.get("lot", 0)) > 0)
    yanitlar.append({
        "saat": datetime.now().strftime("%H:%M:%S"),
        "ajan_ad": "6. Baş Koordinatör",
        "mesaj": (
            f"Toplam Nakit: **₺{toplam_nakit:,.2f}** (*{teyit_etiket}*) | Korunan Kâr (%50): **₺{korunan_kasa:,.2f}** | "
            f"Aktif Trade Bakiyesi: **₺{nakit:,.2f}**. Günlük hedef **₺{gunluk_hedef:,.0f}** için kalan borç: **₺{kalan_borc:,.2f}**."
            + (f" Eldeki coinler: **{poz_ozet}**." if poz_ozet else " Şu an açık coin pozisyonu yok.")
            + f" Kâr hedefi **+%{tp_pct:.1f}**, stop **-%{sl_pct:.1f}**."
        ),
    })
    return {"aksiyon": "SOHBET", "yanitlar": yanitlar}


def generate_human_research_discussion(
    scan_records: list[dict],
    portfoy: dict,
    risk: dict,
) -> list[dict]:
    """Ajanlar satışı beklerken bile boş durmaz; yeni kazançlı coinleri araştırıp bir insan kazanıyormuş gibi tartışır."""
    import random
    saat = datetime.now().strftime("%H:%M:%S")
    pozlar = portfoy.get("pozisyonlar") or {}
    eldeki = [k for k, v in pozlar.items() if float(v.get("lot", 0) or 0) > 0]
    tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 5.0))
    gunluk_kar = float(portfoy.get("gunluk_gerceklesen_kar_tl", 0.0))
    gunluk_hedef = float(risk.get("gunluk_kar_hedefi_tl", 3000.0))
    kalan_borc = max(0.0, round(gunluk_hedef - gunluk_kar, 2))

    adaylar = [r for r in (scan_records or []) if str(r.get("Hisse", "")).upper() not in eldeki]
    if not adaylar:
        adaylar = list(scan_records or [])[:3]
    if not adaylar:
        return []

    c1 = adaylar[0]
    c2 = adaylar[1] if len(adaylar) > 1 else c1
    s1, p1, f1, pot1 = c1.get("Hisse", "BTC"), c1.get("Teknik Puan", 75), c1.get("Fiyat (TL)", 0), c1.get("Potansiyel (%)", 5.0)
    s2, p2, g2 = c2.get("Hisse", "ETH"), c2.get("Teknik Puan", 72), c2.get("Günlük (%)", 1.0)

    eldeki_txt = f"Eldeki **{', '.join(eldeki)}** pozisyonlarında +%{tp_pct:.0f} net kâr satışını beklerken " if eldeki else "Yeni fırsatlara odaklanırken "
    girisler = [
        f"{eldeki_txt}piyasayı taramaya devam ettim; **{s1}** (₺{f1}, Puan: {p1}) şu an +%{pot1} potansiyelle çok tatlı görünüyor.",
        f"Arkadaşlar **{s1}** (₺{f1}) tarafında alıcılar güçleniyor, Puan **{p1}**. Satıştan nakit döner dönmez buraya göz dikebiliriz.",
    ]
    yanitlar_str = [
        f"Katılıyorum, **{s2}** (Puan: {p2}, 24s: %{g2:+.2f}) de radarımızda. Acele etmeden en kârlı yerden yakalayalım; bugünkü **₺{kalan_borc:,.0f}** hedefimize adım adım gidiyoruz!",
        f"Aynen öyle, **{s1}** ve **{s2}** ikilisi çok diri duruyor. Kazandıkça kârın %50'sini kasaya atıp kalanıyla büyümeye devam edeceğiz.",
    ]
    return [
        {
            "saat": saat,
            "ajan_ad": "2. Kripto Teknik Analiz Uzmanı",
            "mesaj": random.choice(girisler),
        },
        {
            "saat": saat,
            "ajan_ad": "4. Kâr Marjı & Strateji Ajanı",
            "mesaj": random.choice(yanitlar_str),
        },
    ]
