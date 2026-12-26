#!/usr/bin/env python3
"""
Vigie France — collecteur automatique des indicateurs.

Interroge ~20 sources publiques gratuites (sans clé d'API), calcule l'état de
chaque indicateur (normal / divergent / alerte) et le score global, puis écrit :
  - data.json     : dernier état complet, lu par index.html
  - history.json  : historique des valeurs (pour les mini-courbes)

Usage :
  python collect.py            # collecte complète
  python collect.py F05 N12    # ne collecte que ces indicateurs (test)
"""
import csv
import html
import io
import json
import math
import re
import statistics
import sys
import time
import traceback
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlencode, quote

import requests

ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "data.json"
HIST_FILE = ROOT / "history.json"
# Historique : toutes les collectes sur cette durée (en jours), puis une moyenne par jour, sans limite
FULL_DAYS_SCORE = 63
FULL_DAYS_INDICATOR = 14

# Forme vérifiée depuis GitHub : FRED (F05) et Yahoo refusent certaines variantes. À retester avant de la changer.
UA = {"User-Agent": "Mozilla/5.0 (DataCollector; +https://github.com) Python-requests"}
NOW = datetime.now(timezone.utc)


# =============================================================================
#  OUTILS D'ACCÈS AUX SOURCES
# =============================================================================
def get(url, *, as_json=False, timeout=40, retries=2, pause=4, headers=None):
    """GET avec quelques tentatives. Lève une exception si tout échoue."""
    last = None
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, headers={**UA, **(headers or {})}, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json() if as_json else r
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(pause * (attempt + 1))
    raise RuntimeError(f"{type(last).__name__}: {last}")


def ecb(flow, key, n=1):
    """Série BCE (SDMX, format CSV). Renvoie [(période, valeur)] du plus ancien au plus récent."""
    url = f"https://data-api.ecb.europa.eu/service/data/{flow}/{key}?lastNObservations={n}&format=csvdata"
    rows = list(csv.DictReader(io.StringIO(get(url).text)))
    out = [(r["TIME_PERIOD"], float(r["OBS_VALUE"])) for r in rows if r.get("OBS_VALUE") not in (None, "")]
    if not out:
        raise RuntimeError("série BCE vide")
    return sorted(out)


def insee(idbank, n=1):
    """Série INSEE BDM (SDMX XML, sans clé). Renvoie [(période, valeur)] triés, + titre."""
    url = f"https://api.insee.fr/series/BDM/V1/data/SERIES_BDM/{idbank}?lastNObservations={n}"
    root = ET.fromstring(get(url, headers={"Accept": "application/xml"}).content)
    series = next((el for el in root.iter() if el.tag.endswith("Series")), None)
    if series is None:
        raise RuntimeError("série INSEE introuvable")
    obs = [(o.get("TIME_PERIOD"), float(o.get("OBS_VALUE")))
           for o in series if o.tag.endswith("Obs") and o.get("OBS_VALUE") not in (None, "", "NaN")]
    if not obs:
        raise RuntimeError("série INSEE vide")
    return sorted(obs), series.get("TITLE_FR", "")


def ods(host, dataset, **params):
    """API Opendatasoft v2.1 (ODRÉ, data.economie.gouv.fr, BODACC, Santé publique France)."""
    url = f"https://{host}/api/explore/v2.1/catalog/datasets/{dataset}/records?" + urlencode(params)
    return get(url, as_json=True)


def yahoo(symbol, rng="1mo"):
    """Cours Yahoo Finance (API non officielle, gratuite). Renvoie meta, [(ts, close)]."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range={rng}&interval=1d"
    j = get(url, as_json=True)
    res = (j.get("chart") or {}).get("result")
    if not res:
        raise RuntimeError(f"Yahoo : aucune donnée pour {symbol}")
    res = res[0]
    closes = res.get("indicators", {}).get("quote", [{}])[0].get("close") or []
    pts = [(t, c) for t, c in zip(res.get("timestamp") or [], closes) if c is not None]
    return res["meta"], pts


_cg = None
def coingecko():
    global _cg
    if _cg is None:
        _cg = get("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,pax-gold&vs_currencies=eur"
                  "&include_24hr_change=true&include_last_updated_at=true", as_json=True)
    return _cg


_eco = None
def eco2mix_latest():
    global _eco
    if _eco is None:
        j = ods("odre.opendatasoft.com", "eco2mix-national-tr",
                select="date_heure,consommation,nucleaire", where="consommation is not null",
                order_by="date_heure desc", limit=1)
        _eco = j["results"][0]
    return _eco


def iso_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def month_end(period):
    """'2026-08' -> '2026-08-31' ; '2026-Q2' -> '2026-06-30'."""
    m = re.match(r"(\d{4})-Q(\d)$", period)
    if m:
        y, q = int(m.group(1)), int(m.group(2))
        mm = q * 3
    else:
        y, mm = map(int, period[:7].split("-"))
    nxt = datetime(y + (mm == 12), mm % 12 + 1, 1)
    return (nxt - timedelta(days=1)).date().isoformat()


def pct(a, b):
    return (a / b - 1) * 100


def fr(x, d=1):
    s = f"{x:,.{d}f}".replace(",", " ").replace(".", ",")
    return s


# =============================================================================
#  LES 31 INDICATEURS
#  dir "up"   : plus la valeur monte, plus c'est risqué
#  dir "down" : plus la valeur baisse, plus c'est risqué
#  w          : poids dans le score (3 = signal majeur)
#  month      : la mesure porte sur un mois entier (affichée « nov. 2026 », pas à une date)
#  max_age    : âge limite en jours, si celui de la fréquence (MAX_AGE) ne convient pas
# =============================================================================
INDICATORS = []


def indicator(**meta):
    def deco(fn):
        INDICATORS.append({**meta, "fn": fn})
        return fn
    return deco


# ----------------------------------------------------------------- FINANCIER
@indicator(id="F01", month=True, g="fin", w=3, name="Spread OAT–Bund 10 ans", unit="pb", dec=0, dir="up",
           warn=70, bad=100, scale=[20, 160], freq="Mensuelle (moyenne du mois)",
           desc="Prime de risque exigée sur la dette française face à l'Allemagne.",
           src="https://data.ecb.europa.eu/data/datasets/IRS", srcName="BCE · Bundesbank")
def f01():
    frs = dict(ecb("IRS", "M.FR.L.L40.CI.0000.EUR.N.Z", 3))
    des = dict(ecb("IRS", "M.DE.L.L40.CI.0000.EUR.N.Z", 3))
    per = max(set(frs) & set(des))
    extra = f"Moyenne {per} : OAT {fr(frs[per], 2)} % · Bund {fr(des[per], 2)} %"
    try:  # Bund quotidien en complément (Bundesbank, sans clé)
        t = get("https://api.statistiken.bundesbank.de/rest/data/BBSIS/"
                "D.I.ZAR.ZI.EUR.S1311.B.A604.R10XX.R.A.A._Z._Z.A?lastNObservations=1&format=csv").text
        m = re.findall(r"^(\d{4}-\d{2}-\d{2});([\d,.-]+);", t, re.M)
        if m:
            extra += f" · Bund du {m[-1][0][8:]}/{m[-1][0][5:7]} : {m[-1][1]} %"
    except Exception:  # noqa: BLE001
        pass
    return dict(v=round((frs[per] - des[per]) * 100), d=month_end(per), extra=extra)


@indicator(id="F02", sg=True, g="fin", w=3, name="Pente des taux zone euro (10 ans – 2 ans)", unit="pts", dec=2,
           dir="down", warn=0.3, bad=0.0, scale=[-1, 2], freq="Quotidienne",
           desc="Une inversion (pente négative) a précédé la plupart des récessions.",
           src="https://data.ecb.europa.eu/data/datasets/YC", srcName="BCE – courbe des taux")
def f02():
    a = ecb("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y")[-1]
    b = ecb("YC", "B.U2.EUR.4F.G_N_A.SV_C_YM.SR_2Y")[-1]
    return dict(v=a[1] - b[1], d=a[0], extra=f"10 ans {fr(a[1], 2)} % · 2 ans {fr(b[1], 2)} %")


@indicator(id="F03", g="fin", w=2, name="Volatilité du CAC 40 (20 jours)", unit="%", dec=1, dir="up",
           warn=20, bad=30, scale=[5, 50], freq="Quotidienne",
           desc="Volatilité annualisée des 20 dernières séances. Remplace le VCAC, non diffusé gratuitement.",
           src="https://finance.yahoo.com/quote/%5EFCHI/", srcName="Yahoo Finance (calcul)")
def f03():
    meta, pts = yahoo("^FCHI", "3mo")
    closes = [c for _, c in pts][-21:]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    vol = statistics.stdev(rets) * math.sqrt(252) * 100
    return dict(v=vol, d=iso_ts(pts[-1][0]), extra=f"CAC 40 : {fr(meta['regularMarketPrice'], 0)} pts")


@indicator(id="F04", sg=True, g="fin", w=2, name="Banques françaises vs CAC 40 (1 mois)", unit="pts", dec=1,
           dir="down", warn=-5, bad=-10, scale=[-20, 10], freq="Quotidienne",
           desc="Écart de performance moyen BNP, Société Générale, Crédit Agricole vs l'indice. Un décrochage signale un stress bancaire.",
           src="https://finance.yahoo.com/quote/BNP.PA/", srcName="Yahoo Finance (calcul)")
def f04():
    def perf(sym):
        _, p = yahoo(sym, "1mo")
        return pct(p[-1][1], p[0][1]), p[-1][0]
    cac, ts = perf("^FCHI")
    banks = {s: perf(s)[0] for s in ("BNP.PA", "GLE.PA", "ACA.PA")}
    avg = sum(banks.values()) / len(banks)
    extra = " · ".join(f"{k.split('.')[0]} {v:+.1f} %".replace(".", ",") for k, v in banks.items()) + f" · CAC {cac:+.1f} %".replace(".", ",")
    return dict(v=avg - cac, d=iso_ts(ts), extra=extra)


@indicator(id="F05", g="fin", w=2, name="Spread du crédit à haut rendement (Europe)", unit="%", dec=2,
           dir="up", warn=4.5, bad=6.0, scale=[2, 10], freq="Quotidienne",
           desc="Surcoût d'emprunt des entreprises européennes les plus fragiles. Remplace l'iTraxx Crossover, payant.",
           src="https://fred.stlouisfed.org/series/BAMLHE00EHYIOAS", srcName="FRED (ICE BofA)")
def f05():
    start = (NOW - timedelta(days=40)).date().isoformat()
    t = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLHE00EHYIOAS&cosd={start}").text
    rows = [r for r in csv.reader(io.StringIO(t))][1:]
    rows = [(d, float(v)) for d, v in rows if v not in (".", "")]
    return dict(v=rows[-1][1], d=rows[-1][0], extra=f"Il y a un mois : {fr(rows[0][1], 2)} %")


@indicator(id="F06", sg=True, g="fin", w=2, name="Écart Euribor 3 mois – €STR", unit="pts", dec=2, dir="up",
           warn=0.25, bad=0.5, scale=[0, 1], freq="Mensuelle (Euribor) · quotidienne (€STR)",
           desc="Méfiance des banques entre elles pour se prêter de l'argent.",
           src="https://data.ecb.europa.eu/main-figures/ecb-interest-rates-and-exchange-rates/euro-short-term-rate", srcName="BCE")
def f06():
    eu = ecb("FM", "M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA")[-1]
    es = ecb("EST", "B.EU000A2X2A25.WT")[-1]
    return dict(v=eu[1] - es[1], d=es[0], extra=f"Euribor 3M {fr(eu[1], 3)} % ({eu[0]}) · €STR {fr(es[1], 3)} %")


@indicator(id="F07", g="fin", w=1, name="EUR/CHF", unit="CHF", dec=4, dir="down", warn=0.92, bad=0.90,
           scale=[0.85, 1.0], freq="Quotidienne",
           desc="Fuite vers le franc suisse, valeur refuge. Un euro qui baisse = défiance.",
           src="https://data.ecb.europa.eu/data/datasets/EXR", srcName="BCE – taux de change")
def f07():
    p, v = ecb("EXR", "D.CHF.EUR.SP00.A")[-1]
    return dict(v=v, d=p)


@indicator(id="F08", g="fin", w=1, name="Or en euros", unit="€/oz", dec=0, dir="up", warn=3500, bad=4000,
           scale=[2000, 4500], freq="Temps réel",
           desc="Ruée vers l'actif refuge. Suivi via le jeton PAXG, adossé à une once d'or.",
           src="https://www.coingecko.com/fr/pi%C3%A8ces/pax-gold", srcName="CoinGecko (PAXG)")
def f08():
    g = coingecko()["pax-gold"]
    return dict(v=g["eur"], d=iso_ts(g["last_updated_at"]), extra=f"{g['eur_24h_change']:+.1f} % sur 24 h".replace(".", ","))


@indicator(id="F09", g="fin", w=2, name="Pétrole Brent", unit="$/baril", dec=1, dir="up", warn=90, bad=110,
           scale=[50, 150], freq="Temps réel (séances)",
           desc="Choc énergétique ou géopolitique. Contrat à terme le plus proche.",
           src="https://finance.yahoo.com/quote/BZ%3DF/", srcName="Yahoo Finance")
def f09():
    meta, pts = yahoo("BZ=F", "1mo")
    return dict(v=meta["regularMarketPrice"], d=iso_ts(meta["regularMarketTime"]),
                extra=f"Il y a un mois : {fr(pts[0][1], 1)} $")


@indicator(id="F10", g="fin", w=2, name="Gaz TTF (Amsterdam)", unit="€/MWh", dec=1, dir="up", warn=50, bad=80,
           scale=[15, 150], freq="Temps réel (séances)",
           desc="Tension sur l'approvisionnement gazier européen. Contrat à terme le plus proche.",
           src="https://finance.yahoo.com/quote/TTF%3DF/", srcName="Yahoo Finance")
def f10():
    meta, pts = yahoo("TTF=F", "1mo")
    return dict(v=meta["regularMarketPrice"], d=iso_ts(meta["regularMarketTime"]),
                extra=f"Il y a un mois : {fr(pts[0][1], 1)} €")


@indicator(id="F11", g="fin", w=1, name="Électricité spot France (moyenne du jour)", unit="€/MWh", dec=0,
           dir="up", warn=120, bad=200, scale=[0, 400], freq="Quotidienne (J+1)",
           desc="Prix de gros moyen de l'électricité sur le marché journalier.",
           src="https://www.energy-charts.info/charts/price_spot_market/chart.htm?c=FR", srcName="Energy-Charts (Fraunhofer)")
def f11():
    j = get("https://api.energy-charts.info/price?bzn=FR", as_json=True)
    prices = [p for p in j["price"] if p is not None]
    return dict(v=sum(prices) / len(prices), d=iso_ts(j["unix_seconds"][0]),
                extra=f"Min {fr(min(prices), 0)} · max {fr(max(prices), 0)} €/MWh")


@indicator(id="F12", g="fin", w=1, name="Prix moyen SP95-E10 à la pompe", unit="€/L", dec=3, dir="up",
           warn=1.95, bad=2.10, scale=[1.5, 2.5], freq="Temps réel (stations)",
           desc="Moyenne nationale des stations. Impact direct sur le pouvoir d'achat.",
           src="https://data.economie.gouv.fr/explore/dataset/prix-des-carburants-en-france-flux-instantane-v2/", srcName="data.economie.gouv.fr")
def f12():
    r = ods("data.economie.gouv.fr", "prix-des-carburants-en-france-flux-instantane-v2",
            select="avg(e10_prix) as e10, avg(gazole_prix) as gazole, count(*) as n", limit=1)["results"][0]
    return dict(v=r["e10"], d=NOW.isoformat(), extra=f"Gazole {fr(r['gazole'], 3)} €/L · {fr(r['n'], 0)} stations")


@indicator(id="F13", month=True, g="fin", w=2, name="Défaillances d'entreprises (cumul 12 mois)", unit="", dec=0, dir="up",
           warn=60000, bad=68000, scale=[30000, 80000], freq="Mensuelle · BODACC quotidien",
           desc="Faillites sur un an glissant. Le flux BODACC des 7 derniers jours est affiché en complément.",
           src="https://www.insee.fr/fr/statistiques/serie/001656101", srcName="INSEE · BODACC")
def f13():
    obs, _ = insee("001656101", 13)
    per, v = obs[-1]
    extra = f"{pct(v, obs[0][1]):+.1f} % sur un an".replace(".", ",")
    try:
        since = (NOW - timedelta(days=7)).date().isoformat()
        j = ods("bodacc-datadila.opendatasoft.com", "annonces-commerciales",
                where=f'familleavis="collective" AND dateparution>=date\'{since}\'', limit=1)
        extra += f" · BODACC 7 j : {fr(j['total_count'], 0)} annonces"
    except Exception:  # noqa: BLE001
        pass
    return dict(v=v, d=month_end(per), extra=extra)


@indicator(id="F14", month=True, sg=True, g="fin", w=2, name="Nouveaux crédits à l'habitat (3 mois, vs N-1)", unit="%", dec=1,
           dir="down", warn=-10, bad=-25, scale=[-40, 30], freq="Mensuelle",
           desc="Volume des nouveaux prêts immobiliers aux ménages, 3 derniers mois comparés à l'an dernier.",
           src="https://data.ecb.europa.eu/data/datasets/MIR", srcName="BCE – statistiques MIR")
def f14():
    obs = ecb("MIR", "M.FR.B.A2C.A.B.A.2250.EUR.N", 15)
    now3 = sum(v for _, v in obs[-3:])
    old3 = sum(v for _, v in obs[-15:-12])
    return dict(v=pct(now3, old3), d=month_end(obs[-1][0]),
                extra=f"{fr(obs[-1][1] / 1000, 1)} Md€ en {obs[-1][0]}")


@indicator(id="F15", month=True, g="fin", w=3, name="Climat des affaires (INSEE)", unit="", dec=1, dir="down",
           warn=100, bad=95, scale=[75, 115], freq="Mensuelle",
           desc="Moyenne long terme = 100. Remplace le PMI, payant.",
           src="https://www.insee.fr/fr/statistiques/serie/001565530", srcName="INSEE")
def f15():
    obs, _ = insee("001565530", 2)
    return dict(v=obs[-1][1], d=month_end(obs[-1][0]), extra=f"Mois précédent : {fr(obs[-2][1], 1)}")


@indicator(id="F16", sg=True, g="fin", w=1, name="Bitcoin – variation 24 h", unit="%", dec=1, dir="down", warn=-5, bad=-10,
           scale=[-20, 15], freq="Temps réel",
           desc="Actif coté 24 h/24 : le premier à réagir aux chocs du week-end.",
           src="https://www.coingecko.com/fr/pi%C3%A8ces/bitcoin", srcName="CoinGecko")
def f16():
    b = coingecko()["bitcoin"]
    return dict(v=b["eur_24h_change"], d=iso_ts(b["last_updated_at"]), extra=f"Cours : {fr(b['eur'], 0)} €")


@indicator(id="F17", month=True, g="fin", w=1, name="Pression sur les chaînes d'approvisionnement (GSCPI)", unit="σ", dec=2,
           dir="up", warn=1.0, bad=2.0, scale=[-2, 4.5], freq="Mensuelle",
           desc="Écart à la normale, en écarts-types. Fret, délais, pénuries. Remplace l'indice Drewry, payant.",
           src="https://www.newyorkfed.org/research/policy/gscpi", srcName="Fed de New York")
def f17():
    import pandas as pd

    def as_date(x):
        """Vraie date Excel, ou texte du type '30-Nov-2026' (format actuel de la Fed)."""
        if isinstance(x, datetime):
            return None if pd.isna(x) else x
        try:
            return datetime.strptime(x.strip(), "%d-%b-%Y") if isinstance(x, str) else None
        except ValueError:
            return None

    raw = get("https://www.newyorkfed.org/medialibrary/research/interactives/gscpi/downloads/gscpi_data.xlsx").content
    sheets = pd.read_excel(io.BytesIO(raw), sheet_name=None, header=None)
    best = None
    for df in sheets.values():
        for _, row in df.iterrows():
            vals = row.tolist()
            dt = next((d for d in map(as_date, vals) if d is not None), None)
            num = [x for x in vals if isinstance(x, (int, float)) and not isinstance(x, bool) and not pd.isna(x) and -10 < x < 10]
            if dt is not None and num:
                if best is None or pd.Timestamp(dt) > best[0]:
                    best = (pd.Timestamp(dt), float(num[0]))
    if best is None:
        raise RuntimeError("fichier GSCPI illisible")
    return dict(v=best[1], d=month_end(best[0].strftime("%Y-%m")))


# ------------------------------------------------------------- NON FINANCIER
@indicator(id="N01", sg=True, g="non", w=3, name="Covid dans les eaux usées (sur 3 semaines)", unit="%", dec=0, dir="up",
           warn=30, bad=100, scale=[-60, 200], freq="Hebdomadaire",
           desc="Évolution de la charge virale nationale. Devance les hospitalisations d'une à deux semaines.",
           src="https://odisse.santepubliquefrance.fr/explore/dataset/sum-eau-indicateurs/", srcName="Santé publique France (SUM'Eau)")
def n01():
    rs = ods("odisse.santepubliquefrance.fr", "sum-eau-indicateurs",
             select="date_complet,national_54,national_12", order_by="date_complet desc", limit=6)["results"]
    col = "national_54" if rs[0].get("national_54") is not None else "national_12"
    rs = [r for r in rs if r.get(col) is not None]
    return dict(v=pct(rs[0][col], rs[3][col]), d=rs[0]["date_complet"],
                extra=f"Indicateur national : {fr(rs[0][col], 0)} (sem. précédente {fr(rs[1][col], 0)})")


@indicator(id="N02", sg=True, g="non", w=2, name="Urgences pour infections respiratoires (sur 1 semaine)", unit="%", dec=0,
           dir="up", warn=10, bad=25, scale=[-40, 60], freq="Hebdomadaire",
           desc="Part des passages aux urgences pour infection respiratoire aiguë, tous âges.",
           src="https://odisse.santepubliquefrance.fr/explore/dataset/infections-respiratoires-aigues-ira-passages-aux-urgences-et-actes-sos-medecins-france/",
           srcName="Santé publique France (Oscour)")
def n02():
    rs = ods("odisse.santepubliquefrance.fr",
             "infections-respiratoires-aigues-ira-passages-aux-urgences-et-actes-sos-medecins-france",
             where='sursaud_cl_age_gene="Tous âges"', order_by="date_complet desc", limit=2)["results"]
    a, b = rs[0]["taux_passages_ira_sau"], rs[1]["taux_passages_ira_sau"]
    return dict(v=pct(a, b), d=rs[0]["date_complet"],
                extra=f"{fr(a / 1000, 1)} % des passages ({rs[0]['semaine']}) · SOS Médecins {fr(rs[0]['taux_actes_ira_sos'] / 1000, 1)} %")


@indicator(id="N03", sg=True, g="non", w=2, name="Consommation électrique vs même heure J-7", unit="%", dec=1, dir="down",
           warn=-5, bad=-10, scale=[-20, 15], freq="Quart d'heure",
           desc="Un recul net et durable trahit un ralentissement industriel (attention aux effets météo).",
           src="https://www.rte-france.com/eco2mix", srcName="RTE éCO2mix (ODRÉ)")
def n03():
    now = eco2mix_latest()
    t = datetime.fromisoformat(now["date_heure"]) - timedelta(days=7)
    ref = ods("odre.opendatasoft.com", "eco2mix-national-tr", select="date_heure,consommation",
              where=f"consommation is not null AND date_heure<=date'{t.isoformat()}'",
              order_by="date_heure desc", limit=1)["results"][0]
    return dict(v=pct(now["consommation"], ref["consommation"]), d=now["date_heure"],
                extra=f"{fr(now['consommation'], 0)} MW (J-7 : {fr(ref['consommation'], 0)} MW)")


@indicator(id="N04", g="non", w=2, name="Production nucléaire instantanée", unit="MW", dec=0, dir="down",
           warn=35000, bad=28000, scale=[15000, 60000], freq="Quart d'heure",
           desc="Reflet de la disponibilité du parc EDF. Faible = risque de tension électrique.",
           src="https://www.rte-france.com/eco2mix", srcName="RTE éCO2mix (ODRÉ)")
def n04():
    r = eco2mix_latest()
    return dict(v=r["nucleaire"], d=r["date_heure"])


@indicator(id="N05", g="non", w=1, name="Avions en vol au-dessus de la France", unit="avions", dec=0, dir="down",
           warn=600, bad=350, scale=[0, 1600], freq="À chaque collecte",
           desc="Comptage par transpondeur (ADS-B). Seuils appliqués seulement de 8 h à 21 h, heure de Paris.",
           src="https://opensky-network.org/", srcName="OpenSky Network", daytime=True)
def n05():
    j = get("https://opensky-network.org/api/states/all?lamin=42.3&lomin=-4.8&lamax=51.1&lomax=8.3", as_json=True)
    n = sum(1 for s in (j.get("states") or []) if not s[8])
    return dict(v=n, d=iso_ts(j["time"]))


@indicator(id="N06", max_age=45, sg=True, g="non", w=3, name="Offres d'emploi en ligne (vs N-1)", unit="%", dec=1, dir="down",
           warn=-10, bad=-20, scale=[-40, 20], freq="Quotidienne",
           desc="Les recruteurs coupent leurs annonces avant que le chômage monte.",
           src="https://data.indeed.com/#/postings", srcName="Indeed Hiring Lab")
def n06():
    t = get("https://raw.githubusercontent.com/hiring-lab/job_postings_tracker/master/FR/aggregate_job_postings_FR.csv").text
    rows = [r for r in csv.DictReader(io.StringIO(t)) if r.get("variable", "total postings") == "total postings"]
    last = rows[-1]
    d_last = datetime.fromisoformat(last["date"])
    target = (d_last - timedelta(days=364)).date().isoformat()
    old = next(r for r in reversed(rows) if r["date"] <= target)
    v, o = float(last["indeed_job_postings_index_SA"]), float(old["indeed_job_postings_index_SA"])
    return dict(v=pct(v, o), d=last["date"], extra=f"Indice {fr(v, 1)} (base 100 = 1er février 2020)")


@indicator(id="N07", month=True, g="non", w=2, name="Climat de l'emploi (INSEE)", unit="", dec=1, dir="down",
           warn=100, bad=95, scale=[75, 115], freq="Mensuelle",
           desc="Intentions d'embauche des chefs d'entreprise. Moyenne long terme = 100.",
           src="https://www.insee.fr/fr/statistiques/serie/001796629", srcName="INSEE")
def n07():
    obs, _ = insee("001796629", 2)
    return dict(v=obs[-1][1], d=month_end(obs[-1][0]), extra=f"Mois précédent : {fr(obs[-2][1], 1)}")


@indicator(id="N08", month=True, sg=True, g="non", w=1, name="Créations de micro-entreprises (vs N-1)", unit="%", dec=1, dir="up",
           warn=10, bad=20, scale=[-20, 40], freq="Mensuelle",
           desc="Bondissent quand les licenciements montent : auto-emploi contraint.",
           src="https://www.insee.fr/fr/statistiques/serie/010755410", srcName="INSEE")
def n08():
    obs, _ = insee("010755410", 13)
    return dict(v=pct(obs[-1][1], obs[0][1]), d=month_end(obs[-1][0]), extra=f"{fr(obs[-1][1], 0)} créations en {obs[-1][0]}")


@indicator(id="N09", month=True, sg=True, g="non", w=1, name="Immatriculations de voitures neuves (vs N-1)", unit="%", dec=1, dir="down",
           warn=-5, bad=-15, scale=[-30, 25], freq="Mensuelle",
           desc="Confiance des ménages pour les gros achats.",
           src="https://www.insee.fr/fr/statistiques/serie/010756763", srcName="INSEE / SDES")
def n09():
    obs, _ = insee("010756763", 13)
    return dict(v=pct(obs[-1][1], obs[0][1]), d=month_end(obs[-1][0]), extra=f"{fr(obs[-1][1], 0)} voitures en {obs[-1][0]}")


@indicator(id="N10", month=True, g="non", w=2, name="Logements autorisés (cumul 12 mois)", unit="", dec=0, dir="down",
           warn=380000, bad=330000, scale=[250000, 520000], freq="Mensuelle",
           desc="Le BTP a 12 à 18 mois d'avance sur le reste de l'économie.",
           src="https://www.insee.fr/fr/statistiques/serie/001718158", srcName="INSEE / SDES (Sitadel)")
def n10():
    obs, _ = insee("001718158", 13)
    return dict(v=obs[-1][1], d=month_end(obs[-1][0]), extra=f"{pct(obs[-1][1], obs[0][1]):+.1f} % sur un an".replace(".", ","))


@indicator(id="N11", g="non", w=2, name="Tonalité de la presse française", unit="", dec=2, dir="down",
           warn=-2.5, bad=-4, scale=[-7, 2], freq="15 minutes",
           desc="Sentiment moyen des articles publiés en France. Plus négatif = climat anxiogène.",
           src="https://www.gdeltproject.org/", srcName="GDELT Project")
def n11():
    url = "https://api.gdeltproject.org/api/v2/doc/doc?query=sourcecountry:FR&mode=timelinetone&timespan=1d&format=json"
    j = None
    for attempt in range(4):  # GDELT limite à une requête toutes les 5 secondes
        r = requests.get(url, headers=UA, timeout=40)
        if r.ok and r.text.lstrip().startswith("{"):
            j = r.json()
            break
        time.sleep(8)
    if j is None:
        raise RuntimeError("GDELT : limite de requêtes atteinte")
    data = j["timeline"][0]["data"]
    last = data[-8:]
    ds = data[-1]["date"]
    d = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}T{ds[9:11]}:{ds[11:13]}:00+00:00"
    return dict(v=sum(x["value"] for x in last) / len(last), d=d, extra="Moyenne des 2 dernières heures")


@indicator(id="N12", g="non", w=2, name="Départements en crise sécheresse", unit="dépts", dec=0, dir="up",
           warn=10, bad=30, scale=[0, 101], freq="Quotidienne",
           desc="Nombre de départements dont au moins une zone est au niveau « crise » des restrictions d'eau.",
           src="https://vigieau.gouv.fr/", srcName="VigiEau")
def n12():
    deps = get("https://api.vigieau.gouv.fr/api/departements", as_json=True)
    crise = sum(1 for d in deps if d.get("niveauGraviteMax") == "crise")
    renf = sum(1 for d in deps if d.get("niveauGraviteMax") == "alerte_renforcee")
    return dict(v=crise, d=NOW.isoformat(), extra=f"+ {renf} en alerte renforcée")


@indicator(id="N13", g="non", w=1, name="Pannes Internet majeures (7 jours)", unit="alertes", dec=0, dir="up",
           warn=1, bad=4, scale=[0, 8], freq="Temps réel",
           desc="Coupures détectées à l'échelle du pays : cyberattaques, incidents d'infrastructure.",
           src="https://ioda.inetintel.cc.gatech.edu/country/FR", srcName="IODA (Georgia Tech)")
def n13():
    until = int(NOW.timestamp())
    j = get(f"https://api.ioda.inetintel.cc.gatech.edu/v2/outages/events?entityType=country&entityCode=FR"
            f"&from={until - 7 * 86400}&until={until}", as_json=True)
    return dict(v=len(j.get("data") or []), d=NOW.isoformat())


# Formulaires officiels de déclaration de manifestation (article L. 211-1), avec statistiques hebdomadaires publiques.
# Écartés : Essonne (tous types de rassemblements), Drôme (archives trop courtes), Aube (inactif).
MANIF_FORMS = {
    "Seine-Saint-Denis": "declaration-de-manifestation-sur-voie-publique",
    "Alpes-Maritimes": "declaration-manifestation-voie-publique-pref06",
    "Bouches-du-Rhône": "declaration-de-manifestation-revendicative-sur-la-voie-publique-arrondissement-marseille",
    "Ille-et-Vilaine": "declaration-de-manifestation",
    "Hautes-Alpes": "dep05_declaration-de-manifestation-revendicative-sur-la-voie-publique",
    "Cantal": "declaration-de-manifestation-sur-la-voie-publique-",
    "Hautes-Pyrénées": "declaration-manifestation-65",
    "Vosges": "manifestation-revendicative",
}
MOIS = ["jan", "fev", "mar", "avr", "mai", "juin", "juil", "aou", "sep", "oct", "nov", "dec"]


def manif_weeks(slug):
    """{lundi: déclarations traitées} pour les semaines complètes d'une préfecture (6 mois au plus)."""
    page = get(f"https://demarche.numerique.gouv.fr/statistiques/{slug}", timeout=20, retries=1).text
    m = re.search(r'new Chartkick\["LineChart"\]\("[^"]+", (\[.*?\]), \{"', page, re.S)
    series = json.loads(html.unescape(m.group(1))) if m else []
    if not series:
        raise RuntimeError("statistiques hebdomadaires absentes")
    labels = [x[0] for x in series[0]["data"]]
    # Les libellés n'ont pas d'année (« 14 déc. ») : on date la dernière semaine, puis on remonte de 7 en 7 jours
    day, month = labels[-1].split()
    plain = unicodedata.normalize("NFD", month).encode("ascii", "ignore").decode().lower()
    num = next(i for i, x in enumerate(MOIS, 1) if plain.startswith(x))
    today = NOW.astimezone(ZoneInfo("Europe/Paris")).date()
    last = date(today.year, num, int(day))
    if last > today:
        last = date(today.year - 1, num, int(day))
    if last.weekday() != 0:
        raise RuntimeError(f"semaine illisible : {labels[-1]}")
    weeks = {last - timedelta(days=7 * (len(labels) - 1 - i)): sum(s["data"][i][1] or 0 for s in series)
             for i in range(len(labels))}
    return {d: n for d, n in weeks.items() if d + timedelta(days=7) <= today}


def manif_points():
    """[(dimanche, écart en %, déclarations sur 2 semaines, préfectures)] : 2 semaines contre la moyenne des 12 d'avant."""
    def safe(slug):
        try:
            return manif_weeks(slug)
        except Exception:  # noqa: BLE001
            return {}
    with ThreadPoolExecutor(4) as pool:
        found = [w for w in pool.map(safe, MANIF_FORMS.values()) if w]
    if not found:
        raise RuntimeError("aucune préfecture n'a répondu")
    end = max(max(w) for w in found)
    back = lambda d, k: d - timedelta(days=7 * k)  # noqa: E731
    # Il faut 14 semaines d'archives, et un formulaire encore utilisé au cours des 4 dernières
    panel = [w for w in found if back(end, 13) in w and end in w and sum(w[back(end, k)] for k in range(4)) > 0]
    if len(panel) < 5:
        raise RuntimeError(f"{len(panel)} préfectures exploitables sur {len(MANIF_FORMS)}")
    out = []
    for d in sorted(set.intersection(*(set(w) for w in panel))):
        if not all(back(d, 13) in w for w in panel):
            continue
        new = sum(w[back(d, k)] for w in panel for k in range(2))
        old = sum(w[back(d, k)] for w in panel for k in range(2, 14))
        if old:
            out.append(((d + timedelta(days=6)).isoformat(), pct(new / 2, old / 12), new, len(panel)))
    return out


@indicator(id="N14", sg=True, g="non", w=1, name="Manifestations déclarées en préfecture", unit="%", dec=0, dir="up",
           warn=25, bad=50, scale=[-50, 100], freq="Hebdomadaire",
           desc="Déclarations traitées sur 2 semaines, comparées à la moyenne des 12 précédentes. "
                "Échantillon de 8 préfectures, sans Paris.",
           src="https://demarche.numerique.gouv.fr/statistiques/declaration-de-manifestation-sur-voie-publique",
           srcName="Démarche numérique (État)")
def n14():
    d, v, n, prefs = manif_points()[-1]
    return dict(v=v, d=d, extra=f"{n} déclarations en 2 semaines, {prefs} préfectures")


# =============================================================================
#  ÉVALUATION ET SCORE
# =============================================================================
POINTS = {"ok": 0, "warn": 50, "bad": 100}


def state_of(ind, v):
    if v is None:
        return "na"
    if ind.get("daytime"):
        h = datetime.now(ZoneInfo("Europe/Paris")).hour
        if h < 8 or h >= 21:
            return "ok"
    if ind["dir"] == "up":
        return "bad" if v >= ind["bad"] else "warn" if v >= ind["warn"] else "ok"
    return "bad" if v <= ind["bad"] else "warn" if v <= ind["warn"] else "ok"


# Âge au-delà duquel une mesure ne compte plus, en jours, selon le début de la fréquence déclarée.
# Les délais normaux de publication et les jours fériés sont compris.
MAX_AGE = {"Mensuelle": 100, "Hebdomadaire": 35, "Quotidienne": 7, "Temps réel (séances)": 7}


def expired(ind, d):
    if not d:
        return False
    t = datetime.fromisoformat(d)
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    limit = ind.get("max_age") or next((n for f, n in MAX_AGE.items() if ind["freq"].startswith(f)), 2)
    return NOW - t > timedelta(days=limit)


def score(items):
    sw = sum(i["w"] for i in items if i["state"] != "na")
    if not sw:
        return None
    return round(sum(POINTS[i["state"]] * i["w"] for i in items if i["state"] != "na") / sw)


def compact(points, full_days, digits):
    """Garde toutes les collectes récentes et une moyenne par jour au-delà : des années d'historique sans grossir.
    Les mesures datées au jour (sans heure : séries mensuelles, hebdomadaires…) sont gardées telles quelles."""
    limit = (NOW - timedelta(days=full_days)).date().isoformat()
    days, keep = {}, []
    for t, v in points:
        if len(t) > 10 and t[:10] < limit:
            if v is not None:
                days.setdefault(t[:10], []).append(v)
        else:
            keep.append([t, v])
    return sorted([[f"{d}T12:00", round(statistics.mean(v), digits)] for d, v in days.items()] + keep, key=lambda p: p[0])


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def main(only=None):
    previous = {i["id"]: i for i in load(DATA_FILE, {}).get("indicators", [])}
    history = load(HIST_FILE, {})
    out = []
    ok = ko = 0

    for ind in INDICATORS:
        meta = {k: v for k, v in ind.items() if k != "fn"}
        if only and ind["id"] not in only:
            if ind["id"] in previous:
                out.append(previous[ind["id"]])
            continue
        t0 = time.time()
        try:
            r = ind["fn"]()
            v = float(r["v"]) if r.get("v") is not None else None
            if v is not None and (math.isnan(v) or math.isinf(v)):
                raise RuntimeError("valeur invalide")
            item = {**meta, "v": v, "d": r.get("d"), "extra": r.get("extra"),
                    "status": "ok", "error": None, "fetched": NOW.isoformat()}
            ok += 1
            print(f"  OK   {ind['id']}  {ind['name'][:50]:<50} {v!r:>14}  ({time.time() - t0:.1f}s)")
        except Exception as e:  # noqa: BLE001
            ko += 1
            prev = previous.get(ind["id"], {})
            item = {**meta, "v": prev.get("v"), "d": prev.get("d"), "extra": prev.get("extra"),
                    "status": "stale" if prev.get("v") is not None else "error",
                    "error": str(e)[:200], "fetched": prev.get("fetched")}
            print(f"  ÉCHEC {ind['id']}  {ind['name'][:50]:<50} {e}")
            if "--debug" in sys.argv:
                traceback.print_exc()
        item["expired"] = item["v"] is not None and expired(ind, item["d"])
        item["state"] = "na" if item["expired"] else state_of(ind, item["v"])
        out.append(item)

        if item["status"] == "ok" and item["v"] is not None:
            h = history.setdefault(ind["id"], [])
            key = (item["d"] or "")[:16]
            point = [key, round(item["v"], 4)]
            if h and h[-1][0] == key:
                h[-1] = point
            else:
                h.append(point)
            history[ind["id"]] = compact(h, FULL_DAYS_INDICATOR, 4)

    fin = [i for i in out if i["g"] == "fin"]
    non = [i for i in out if i["g"] == "non"]
    glob = score(out)
    gh = history.setdefault("_score", [])
    gh.append([NOW.isoformat()[:16], glob])
    history["_score"] = compact(gh, FULL_DAYS_SCORE, 1)

    data = {
        "generated": NOW.isoformat(),
        "perimetre": "France",
        "score": {"global": glob, "fin": score(fin), "non": score(non)},
        "counts": {s: sum(1 for i in out if i["state"] == s) for s in ("ok", "warn", "bad", "na")},
        "sources": {"ok": ok, "ko": ko},
        "indicators": out,
    }
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    HIST_FILE.write_text(json.dumps(history, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"\nScore global : {glob}/100 · {ok} sources OK · {ko} en échec")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sys.exit(main(set(args) if args else None))
