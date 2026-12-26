#!/usr/bin/env python3
"""
Vigie France — reconstitution estimée du score depuis le 1er janvier 2000.

À lancer une seule fois, à la main : python reconstituer.py
Recalcule le score (chaque semaine, puis chaque jour sur les 12 derniers mois) à partir des archives des sources, avec les seuils, les poids et
la formule de collect.py, puis l'écrit dans estimation.json avec les archives de chaque indicateur.
history.json, qui contient les collectes réelles, n'est jamais modifié.

C'est une estimation :
  - les indicateurs sans archives gratuites sont absents (F11, F12, N05, N11) ;
  - les autres entrent dans le score à la date où leurs archives commencent : 12 en 2000, 27 en 2026 ;
  - quand une source est trop récente, une série voisine la précède (NOTES) ;
  - les seuils sont ceux d'aujourd'hui, sans correction de l'inflation ;
  - les délais de publication mensuels sont des ordres de grandeur (LAG) ;
  - les chiffres sont ceux d'aujourd'hui, révisions comprises ;
  - les mesures « temps réel » sont remplacées par une valeur par jour.
"""
import csv
import io
import json
import math
import re
import statistics
import sys
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import collect as c

TODAY = c.NOW.date()
START = date(2000, 1, 1)
DAILY = TODAY - timedelta(days=366)  # un point par jour depuis cette date, un par semaine avant
FETCH = START - timedelta(days=60)   # marge pour les comparaisons à J-7, 1 mois, etc.
# Jours entre la fin de la période mesurée et sa publication (négatif : publié avant la fin du mois)
LAG = {"F01": 12, "F06": 2, "F13": 45, "F14": 35, "F15": -7, "F17": 6,
       "N07": -7, "N08": 18, "N09": 25, "N10": 28}
# Séries qui précèdent la source actuelle, affichées sous le graphique de l'indicateur
NOTES = {
    "F02": "Avant septembre 2004 : taux allemands (Bundesbank).",
    "F04": "Avant décembre 2001 : sans le Crédit Agricole, pas encore coté.",
    "F06": "Avant octobre 2019 : Eonia au lieu de l'€STR.",
    "F08": "Avant les 12 derniers mois : cours de l'or à New York, converti en euros.",
    "F09": "Avant août 2007 : prix au comptant (FRED).",
    "F10": "Avant octobre 2017 : prix mensuel du gaz en Europe (FMI), converti en €/MWh.",
    "N12": "Un relevé par mois avant les 12 derniers mois.",
}


class Series:
    """Valeurs datées ; upto(jour) renvoie celles qui étaient connues ce jour-là."""
    def __init__(self, points, lag=0):
        self.lag = lag
        self.pts = sorted((d + timedelta(days=lag), v) for d, v in points)
        self.days = [d for d, _ in self.pts]

    def upto(self, day):
        return self.pts[:bisect_right(self.days, day)]

    def last(self, day, n=1):
        k = bisect_right(self.days, day)
        p = [v for _, v in self.pts[max(0, k - n):k]]
        if len(p) < n:
            raise LookupError("pas assez d'archives")
        return p


def day(s):
    return date.fromisoformat(s[:10])


def monthly(obs, lag):
    return Series([(day(c.month_end(p)), v) for p, v in obs], lag)


def splice(old, new):
    """L'ancienne série jusqu'à la veille du début de la nouvelle."""
    first = min(d for d, _ in new)
    return [x for x in old if x[0] < first] + new


def fred(sid):
    t = c.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={FETCH}").text
    return [(day(a), float(b)) for a, b in list(csv.reader(io.StringIO(t)))[1:] if b not in (".", "")]


def bundesbank(years):
    t = c.get(f"https://api.statistiken.bundesbank.de/rest/data/BBSIS/D.I.ZST.ZI.EUR.S1311.B.A604.R{years}XX.R.A.A._Z._Z.A"
              f"?startPeriod={FETCH}&format=csv").text
    return [(day(d), float(v.replace(",", "."))) for d, v in re.findall(r"^(\d{4}-\d{2}-\d{2});(-?\d+,\d+);", t, re.M)]


def ecb(flow, key, n=12000):
    return Series([(day(p), v) for p, v in c.ecb(flow, key, n)])


def ecb_monthly(flow, key, lag, n=400):
    return monthly(c.ecb(flow, key, n), lag)


def insee(idbank, lag, n=400):
    return monthly(c.insee(idbank, n)[0], lag)


def quotes(sym):
    a, b = (int(datetime(x.year, x.month, x.day, tzinfo=timezone.utc).timestamp()) for x in (FETCH, TODAY + timedelta(days=1)))
    j = c.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{c.quote(sym)}?period1={a}&period2={b}&interval=1d", as_json=True)
    x = j["chart"]["result"][0]
    return [(datetime.fromtimestamp(t, timezone.utc).date(), v)
            for t, v in zip(x["timestamp"], x["indicators"]["quote"][0]["close"]) if v]


def yahoo(sym):
    return Series(quotes(sym))


def month_perf(s, d):
    k = bisect_right(s.days, d)
    known = s.pts[max(0, k - 30):k]
    if not known or s.days[0] > known[-1][0] - timedelta(days=30):
        raise LookupError("pas encore coté depuis un mois")
    p = [v for t, v in known if t >= known[-1][0] - timedelta(days=30)]  # un mois avant la dernière séance
    return c.pct(p[-1], p[0])


# ---- une fonction par indicateur : elle télécharge l'archive et renvoie (série datée, f(jour) -> valeur connue ce jour-là)
def f01():
    a, b = (ecb_monthly("IRS", f"M.{k}.L.L40.CI.0000.EUR.N.Z", LAG["F01"]) for k in ("FR", "DE"))
    return a, lambda d: round((a.last(d)[0] - b.last(d)[0]) * 100)


def f02():
    a, b = (Series(splice(bundesbank(k), ecb("YC", f"B.U2.EUR.4F.G_N_A.SV_C_YM.SR_{int(k)}Y").pts)) for k in ("10", "02"))
    return a, lambda d: a.last(d)[0] - b.last(d)[0]


def f03():
    s = yahoo("^FCHI")

    def f(d):
        p = s.last(d, 21)
        return statistics.stdev(math.log(y / x) for x, y in zip(p, p[1:])) * math.sqrt(252) * 100
    return s, f


def f04():
    cac, *banks = [yahoo(x) for x in ("^FCHI", "BNP.PA", "GLE.PA", "ACA.PA")]

    def f(d):
        perfs = []
        for b in banks:
            try:
                perfs.append(month_perf(b, d))
            except LookupError:
                continue  # banque pas encore cotée
        if not perfs:
            raise LookupError("aucune banque cotée")
        return statistics.mean(perfs) - month_perf(cac, d)
    return cac, f


def f05():
    s = Series(fred("BAMLHE00EHYIOAS"), 1)  # FRED ne diffuse plus que les 3 dernières années
    return s, lambda d: s.last(d)[0]


def f06():
    e = ecb_monthly("FM", "M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA", LAG["F06"])
    r = Series(splice(ecb("EON", "D.EONIA_TO.RATE").pts, ecb("EST", "B.EU000A2X2A25.WT").pts))
    return r, lambda d: e.last(d)[0] - r.last(d)[0]


def f07():
    s = ecb("EXR", "D.CHF.EUR.SP00.A")
    return s, lambda d: s.last(d)[0]


def f08():
    j = c.get("https://api.coingecko.com/api/v3/coins/pax-gold/market_chart?vs_currency=eur&days=365&interval=daily", as_json=True)
    usd = ecb("EXR", "D.USD.EUR.SP00.A")
    old = [(d, v / usd.last(d)[0]) for d, v in quotes("GC=F")]
    s = Series(splice(old, [(datetime.fromtimestamp(t / 1000, timezone.utc).date(), v) for t, v in j["prices"]]))
    return s, lambda d: s.last(d)[0]


def f09():
    s = Series(splice(fred("DCOILBRENTEU"), quotes("BZ=F")))
    return s, lambda d: s.last(d)[0]


def f10():
    usd = ecb("EXR", "D.USD.EUR.SP00.A")
    # FMI : dollars par million de BTU, daté du 1er du mois, connu après sa fin ; 1 MWh = 3,412 millions de BTU
    old = [(day(c.month_end(f"{d:%Y-%m}")), v * 3.412) for d, v in fred("PNGASEUUSDM")]
    s = Series(splice([(d, v / usd.last(d)[0]) for d, v in old], quotes("TTF=F")))
    return s, lambda d: s.last(d)[0]


def last_insee(iid, idbank):
    s = insee(idbank, LAG[iid])
    return s, lambda d: s.last(d)[0]


def yoy_insee(iid, idbank):
    s = insee(idbank, LAG[iid])

    def f(d):
        p = s.last(d, 13)
        if not p[0]:
            raise LookupError("série vide un an plus tôt")  # micro-entreprises : créées en 2009
        return c.pct(p[-1], p[0])
    return s, f


def f14():
    s = ecb_monthly("MIR", "M.FR.B.A2C.A.B.A.2250.EUR.N", LAG["F14"])

    def f(d):
        p = s.last(d, 15)
        return c.pct(sum(p[-3:]), sum(p[:3]))
    return s, f


def f16():
    s = yahoo("BTC-EUR")

    def f(d):
        a, b = s.last(d, 2)
        return c.pct(b, a)
    return s, f


def f17():
    import pandas as pd
    raw = c.get("https://www.newyorkfed.org/medialibrary/research/interactives/gscpi/downloads/gscpi_data.xlsx").content
    pts = []
    for df in pd.read_excel(io.BytesIO(raw), sheet_name=None, header=None).values():
        for row in df.itertuples(index=False):
            try:
                pts.append((datetime.strptime(str(row[0]).strip(), "%d-%b-%Y").date(), float(row[1])))
            except (ValueError, IndexError):
                continue
    s = Series([p for p in pts if not math.isnan(p[1])], LAG["F17"])
    return s, lambda d: s.last(d)[0]


def pages(host, dataset, **params):
    out = []
    while True:
        r = c.ods(host, dataset, limit=100, offset=len(out), **params)["results"]
        out += r
        if len(r) < 100:
            return out


def n01():
    rs = pages("odisse.santepubliquefrance.fr", "sum-eau-indicateurs",
               select="date_complet,national_54,national_12", order_by="date_complet desc")
    lag = max(0, (TODAY - day(rs[0]["date_complet"])).days - 6)  # délai observé, publication hebdomadaire
    s = Series([(day(r["date_complet"]), (r["national_54"], r["national_12"])) for r in rs], lag)

    def f(d):
        p = s.last(d, 6)
        k = 0 if p[-1][0] is not None else 1
        p = [x[k] for x in p if x[k] is not None]
        return c.pct(p[-1], p[-4])
    return s, f


def n02():
    rs = pages("odisse.santepubliquefrance.fr",
               "infections-respiratoires-aigues-ira-passages-aux-urgences-et-actes-sos-medecins-france",
               where='sursaud_cl_age_gene="Tous âges"', order_by="date_complet desc")
    lag = max(0, (TODAY - day(rs[0]["date_complet"])).days - 6)
    s = Series([(day(r["date_complet"]), r["taux_passages_ira_sau"]) for r in rs if r["taux_passages_ira_sau"] is not None], lag)

    def f(d):
        a, b = s.last(d, 2)
        return c.pct(b, a)
    return s, f


_rte = {}
def rte(col):
    """Moyennes par jour (RTE) : données consolidées, puis temps réel pour les derniers mois."""
    if col not in _rte:
        out = {}
        for ds in ("eco2mix-national-cons-def", "eco2mix-national-tr"):
            rs = c.ods("odre.opendatasoft.com", ds, select=f"avg({col}) as v, count({col}) as n",
                       where=f"{col} is not null AND date_heure>=date'{FETCH}'",
                       group_by="date_format(date_heure,'yyyy-MM-dd') as j", limit=20000)["results"]
            out.update({r["j"]: r["v"] for r in rs if r["n"] >= 40})  # jours complets seulement
        _rte[col] = Series([(day(j), v) for j, v in out.items()])
    return _rte[col]


def n03():
    s = rte("consommation")
    by_day = dict(s.pts)

    def f(d):
        t, v = s.upto(d)[-1]
        return c.pct(v, by_day[t - timedelta(days=7)])
    return s, f


def n04():
    s = rte("nucleaire")
    return s, lambda d: s.last(d)[0]


def n06():
    t = c.get("https://raw.githubusercontent.com/hiring-lab/job_postings_tracker/master/FR/aggregate_job_postings_FR.csv").text
    v = {day(r["date"]): float(r["indeed_job_postings_index_SA"]) for r in csv.DictReader(io.StringIO(t))
         if r.get("variable", "total postings") == "total postings"}
    s = Series([(k, c.pct(x, v[k - timedelta(days=364)])) for k, x in v.items() if k - timedelta(days=364) in v],
               (TODAY - max(v)).days)
    return s, lambda d: s.last(d)[0]


def n12():
    """Un relevé par mois, puis par semaine sur 12 mois, pour ménager le service public VigiEau. Archives depuis 2012."""
    def crise(d):
        j = c.get(f"https://api.vigieau.gouv.fr/api/departements?date={d}", as_json=True)
        return d, sum(x.get("niveauGraviteMax") == "crise" for x in j), any(x.get("niveauGraviteMax") for x in j)
    days = [date(y, m, 15) for y in range(2012, TODAY.year + 1) for m in range(1, 13)]
    days = [d for d in days if d < DAILY - timedelta(days=7)] + [TODAY - timedelta(days=k) for k in range(0, 374, 7)]
    with ThreadPoolExecutor(4) as p:
        got = sorted(p.map(crise, days))
    first = next(d for d, _, known in got if known)  # avant : base vide, et non absence de sécheresse
    s = Series([(d, n) for d, n, _ in got if d >= first])
    return s, lambda d: s.last(d)[0]


def n13():
    """Archives utilisables depuis 2023 : IODA ne donne rien avant 2022, et 2022 sert de rodage (120 alertes)."""
    ts = lambda d, h=0: int(datetime(d.year, d.month, d.day, h, tzinfo=timezone.utc).timestamp())  # noqa: E731
    first, ev = date(2023, 1, 1), []
    for y in range(first.year, TODAY.year + 1):
        ev += c.get("https://api.ioda.inetintel.cc.gatech.edu/v2/outages/events?entityType=country&entityCode=FR"
                    f"&from={ts(date(y, 1, 1))}&until={ts(date(y + 1, 1, 1)) - 1}", as_json=True)["data"] or []
    starts = sorted({e["start"] for e in ev})
    s = Series([(first + timedelta(days=k), None) for k in range((TODAY - first).days)])

    def f(d):
        if d < first:
            raise LookupError("pas d'archives")
        end = ts(d, 23) + 3599
        return sum(end - 7 * 86400 < x <= end for x in starts)  # comme la source : pannes commencées dans la semaine
    return s, f


def n14():
    pts = c.manif_points()
    s = Series([(day(d), v) for d, v, *_ in pts], 1)
    return s, lambda d: s.last(d)[0]


SOURCES = {
    "F01": f01, "F02": f02, "F03": f03, "F04": f04, "F05": f05, "F06": f06, "F07": f07, "F08": f08,
    "F09": f09, "F10": f10,
    "F13": lambda: last_insee("F13", "001656101"), "F14": f14, "F15": lambda: last_insee("F15", "001565530"),
    "F16": f16, "F17": f17, "N01": n01, "N02": n02, "N03": n03, "N04": n04, "N06": n06,
    "N07": lambda: last_insee("N07", "001796629"), "N08": lambda: yoy_insee("N08", "010755410"),
    "N09": lambda: yoy_insee("N09", "010756763"), "N10": lambda: last_insee("N10", "001718158"),
    "N12": n12, "N13": n13, "N14": n14,
}


def main():
    def load(iid):
        try:
            return iid, SOURCES[iid](), None
        except Exception as e:  # noqa: BLE001
            return iid, None, str(e)[:120]
    with ThreadPoolExecutor(8) as p:
        got = list(p.map(load, SOURCES))
    funcs = {i: g[1] for i, g, _ in got if g}
    for i, g, err in got:
        if not g:
            print(f"  ABSENT {i} : {err}")

    meta = {i["id"]: i for i in c.INDICATORS}
    live = {i["id"]: i for i in c.load(c.DATA_FILE, {}).get("indicators", [])}

    def at(d):
        items = []
        for iid, f in funcs.items():
            try:
                v = f(d)
            except (LookupError, ZeroDivisionError):
                continue
            items.append({"id": iid, "w": meta[iid]["w"], "v": v, "state": c.state_of(meta[iid], v)})
        return items

    print(f"\nContrôle au {TODAY} : estimation face à la dernière collecte réelle")
    now = {i["id"]: i for i in at(TODAY)}
    for iid, i in now.items():
        r = live.get(iid, {})
        print(f"  {'=' if r.get('state') == i['state'] else '≠'} {iid} estimé {i['v']:>12.2f} {i['state']:<4} | réel {r.get('v') or 0:>12.2f} {r.get('state')}")
    same = [live[k] for k in now if k in live]
    print(f"  Score estimé {c.score(list(now.values()))} | réel, mêmes indicateurs {c.score(same)} | réel complet {c.score(list(live.values()))}")

    history = c.load(c.HIST_FILE, {})
    first = min((t for t, _ in history.get("_score", [])), default=TODAY.isoformat())[:10]
    points, counts, seen = [], [], dict.fromkeys(funcs, 0)
    d = START
    while d.isoformat() < first:
        items = at(d)
        counts.append(len(items))
        for i in items:
            seen[i["id"]] += 1
        points.append([d.isoformat(), c.score(items), len(items)])
        d += timedelta(days=1 if d >= DAILY else 7)
    est = {"n": len(funcs), "notes": NOTES, "_score": points}
    for iid, g, _ in got:  # archives de chaque indicateur, à leur date de mesure, jusqu'à la première collecte réelle
        if not g:
            continue
        first_i = min((t for t, _ in history.get(iid, [])), default=TODAY.isoformat())[:10]
        est[iid], digits = [], max(2, meta[iid]["dec"] + 1)
        weeks = {}  # avant les 12 derniers mois : la dernière mesure de chaque semaine
        for known in sorted(set(g[0].days)):
            measured = known - timedelta(days=g[0].lag)
            if START <= measured and measured.isoformat() < first_i:
                weeks[measured if measured >= DAILY else measured.isocalendar()[:2]] = (measured, known)
        for measured, known in weeks.values():
            try:
                est[iid].append([measured.isoformat(), round(g[1](known), digits)])
            except (LookupError, ZeroDivisionError):
                continue
    print("Archives :", {k: (len(v), v[0][0]) for k, v in est.items() if k[0] in "FN" and v})
    vals = [v for _, v, _ in points]
    print(f"\n{len(points)} points, {min(counts)} à {max(counts)} indicateurs, score de {min(vals)} à {max(vals)}")
    for y in range(START.year, TODAY.year + 1):
        yr = [(t, v, n) for t, v, n in points if t[:4] == str(y)]
        top = max(yr, key=lambda x: x[1])
        print(f"  {y} : moyenne {statistics.mean(v for _, v, _ in yr):.0f}, maximum {top[1]} le {top[0]}, {yr[0][2]} à {yr[-1][2]} indicateurs")
    if "--dry" not in sys.argv:
        (c.ROOT / "estimation.json").write_text(json.dumps(est, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
