#!/usr/bin/env python3
"""
Vigie France — reconstitution estimée du score sur les 12 derniers mois.

À lancer une seule fois, à la main : python reconstituer.py
Recalcule le score jour par jour à partir des archives des sources, avec les seuils, les poids et
la formule de collect.py, puis l'écrit dans estimation.json avec les archives de chaque indicateur.
history.json, qui contient les collectes réelles, n'est jamais modifié.

C'est une estimation :
  - les indicateurs sans archives gratuites sont absents (F11, F12, N05, N11) ;
  - les délais de publication mensuels sont des ordres de grandeur (LAG) ;
  - les chiffres sont ceux d'aujourd'hui, révisions comprises ;
  - les mesures « temps réel » sont remplacées par une valeur par jour.
"""
import csv
import io
import json
import math
import statistics
import sys
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import collect as c

TODAY = c.NOW.date()
START = TODAY - timedelta(days=366)
FETCH = START - timedelta(days=60)  # marge pour les comparaisons à J-7, 1 mois, etc.
# Jours entre la fin de la période mesurée et sa publication (négatif : publié avant la fin du mois)
LAG = {"F01": 12, "F06": 2, "F13": 45, "F14": 35, "F15": -7, "F17": 6,
       "N07": -7, "N08": 18, "N09": 25, "N10": 28}


class Series:
    """Valeurs datées ; upto(jour) renvoie celles qui étaient connues ce jour-là."""
    def __init__(self, points, lag=0):
        self.lag = lag
        self.pts = sorted((d + timedelta(days=lag), v) for d, v in points)
        self.days = [d for d, _ in self.pts]

    def upto(self, day):
        return self.pts[:bisect_right(self.days, day)]

    def last(self, day, n=1):
        p = [v for _, v in self.upto(day)[-n:]]
        if len(p) < n:
            raise LookupError("pas assez d'archives")
        return p


def day(s):
    return date.fromisoformat(s[:10])


def monthly(obs, lag):
    return Series([(day(c.month_end(p)), v) for p, v in obs], lag)


def ecb(flow, key, n=330):
    return Series([(day(p), v) for p, v in c.ecb(flow, key, n)])


def ecb_monthly(flow, key, lag, n=30):
    return monthly(c.ecb(flow, key, n), lag)


def insee(idbank, lag, n=30):
    return monthly(c.insee(idbank, n)[0], lag)


def yahoo(sym):
    return Series([(datetime.fromtimestamp(t, timezone.utc).date(), v) for t, v in c.yahoo(sym, "2y")[1]])


def month_perf(s, d):
    known = s.upto(d)
    p = [v for t, v in known if t >= known[-1][0] - timedelta(days=30)]  # un mois avant la dernière séance
    return c.pct(p[-1], p[0])


# ---- une fonction par indicateur : elle télécharge l'archive et renvoie (série datée, f(jour) -> valeur connue ce jour-là)
def f01():
    a, b = (ecb_monthly("IRS", f"M.{k}.L.L40.CI.0000.EUR.N.Z", LAG["F01"]) for k in ("FR", "DE"))
    return a, lambda d: round((a.last(d)[0] - b.last(d)[0]) * 100)


def f02():
    a, b = (ecb("YC", f"B.U2.EUR.4F.G_N_A.SV_C_YM.SR_{k}") for k in ("10Y", "2Y"))
    return a, lambda d: a.last(d)[0] - b.last(d)[0]


def f03():
    s = yahoo("^FCHI")

    def f(d):
        p = s.last(d, 21)
        return statistics.stdev(math.log(y / x) for x, y in zip(p, p[1:])) * math.sqrt(252) * 100
    return s, f


def f04():
    cac, *banks = [yahoo(x) for x in ("^FCHI", "BNP.PA", "GLE.PA", "ACA.PA")]
    return cac, lambda d: statistics.mean(month_perf(b, d) for b in banks) - month_perf(cac, d)


def f05():
    t = c.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLHE00EHYIOAS&cosd={FETCH}").text
    s = Series([(day(a), float(b)) for a, b in list(csv.reader(io.StringIO(t)))[1:] if b not in (".", "")], 1)
    return s, lambda d: s.last(d)[0]


def f06():
    e, r = ecb_monthly("FM", "M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA", LAG["F06"]), ecb("EST", "B.EU000A2X2A25.WT")
    return r, lambda d: e.last(d)[0] - r.last(d)[0]


def f07():
    s = ecb("EXR", "D.CHF.EUR.SP00.A")
    return s, lambda d: s.last(d)[0]


def f08():
    j = c.get("https://api.coingecko.com/api/v3/coins/pax-gold/market_chart?vs_currency=eur&days=365&interval=daily", as_json=True)
    s = Series([(datetime.fromtimestamp(t / 1000, timezone.utc).date(), v) for t, v in j["prices"]])
    return s, lambda d: s.last(d)[0]


def last_yahoo(sym):
    s = yahoo(sym)
    return s, lambda d: s.last(d)[0]


def last_insee(iid, idbank):
    s = insee(idbank, LAG[iid])
    return s, lambda d: s.last(d)[0]


def yoy_insee(iid, idbank):
    s = insee(idbank, LAG[iid])

    def f(d):
        p = s.last(d, 13)
        return c.pct(p[-1], p[0])
    return s, f


def f14():
    s = ecb_monthly("MIR", "M.FR.B.A2C.A.B.A.2250.EUR.N", LAG["F14"], 36)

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


def n01():
    rs = c.ods("odisse.santepubliquefrance.fr", "sum-eau-indicateurs",
               select="date_complet,national_54,national_12", order_by="date_complet desc", limit=80)["results"]
    lag = max(0, (TODAY - day(rs[0]["date_complet"])).days - 6)  # délai observé, publication hebdomadaire
    s = Series([(day(r["date_complet"]), (r["national_54"], r["national_12"])) for r in rs], lag)

    def f(d):
        p = s.last(d, 6)
        k = 0 if p[-1][0] is not None else 1
        p = [x[k] for x in p if x[k] is not None]
        return c.pct(p[-1], p[-4])
    return s, f


def n02():
    rs = c.ods("odisse.santepubliquefrance.fr",
               "infections-respiratoires-aigues-ira-passages-aux-urgences-et-actes-sos-medecins-france",
               where='sursaud_cl_age_gene="Tous âges"', order_by="date_complet desc", limit=80)["results"]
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
                       group_by="date_format(date_heure,'yyyy-MM-dd') as j", limit=1000)["results"]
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
    """Un relevé par semaine, pour ménager le service public VigiEau."""
    def crise(d):
        j = c.get(f"https://api.vigieau.gouv.fr/api/departements?date={d}", as_json=True)
        return d, sum(x.get("niveauGraviteMax") == "crise" for x in j)
    with ThreadPoolExecutor(3) as p:
        s = Series(list(p.map(crise, [TODAY - timedelta(days=k) for k in range(0, 374, 7)])))
    return s, lambda d: s.last(d)[0]


def n13():
    a, b = (int(datetime(x.year, x.month, x.day, tzinfo=timezone.utc).timestamp()) for x in (FETCH, TODAY + timedelta(days=1)))
    ev = c.get("https://api.ioda.inetintel.cc.gatech.edu/v2/outages/events?entityType=country&entityCode=FR"
               f"&from={a}&until={b}", as_json=True)["data"]

    s = Series([(FETCH + timedelta(days=k), None) for k in range((TODAY - FETCH).days)])

    def f(d):
        end = int(datetime(d.year, d.month, d.day, 23, 59, tzinfo=timezone.utc).timestamp())
        return sum(end - 7 * 86400 < e["start"] <= end for e in ev)  # comme la source : pannes commencées dans la semaine
    return s, f


SOURCES = {
    "F01": f01, "F02": f02, "F03": f03, "F04": f04, "F05": f05, "F06": f06, "F07": f07, "F08": f08,
    "F09": lambda: last_yahoo("BZ=F"), "F10": lambda: last_yahoo("TTF=F"),
    "F13": lambda: last_insee("F13", "001656101"), "F14": f14, "F15": lambda: last_insee("F15", "001565530"),
    "F16": f16, "F17": f17, "N01": n01, "N02": n02, "N03": n03, "N04": n04, "N06": n06,
    "N07": lambda: last_insee("N07", "001796629"), "N08": lambda: yoy_insee("N08", "010755410"),
    "N09": lambda: yoy_insee("N09", "010756763"), "N10": lambda: last_insee("N10", "001718158"),
    "N12": n12, "N13": n13,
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
            except (LookupError, KeyError, IndexError):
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
        points.append([f"{d}T12:00", c.score(items)])
        d += timedelta(days=1)
    est = {"n": len(funcs), "_score": [[t[:10], v] for t, v in points]}
    for iid, g, _ in got:  # archives de chaque indicateur, à leur date de mesure, jusqu'à la première collecte réelle
        if not g:
            continue
        first_i = min((t for t, _ in history.get(iid, [])), default=TODAY.isoformat())[:10]
        est[iid] = []
        for known in sorted(set(g[0].days)):
            measured = known - timedelta(days=g[0].lag)
            if START <= measured and measured.isoformat() < first_i:
                try:
                    est[iid].append([measured.isoformat(), round(g[1](known), 4)])
                except (LookupError, KeyError, IndexError):
                    continue
    print("Archives :", {k: len(v) for k, v in est.items() if k != "n"})
    vals = [v for _, v in points]
    print(f"\n{len(points)} jours, {min(counts)} à {max(counts)} indicateurs, score de {min(vals)} à {max(vals)}")
    print("Jours sans valeur :", {k: len(points) - n for k, n in seen.items() if n < len(points)} or "aucun")
    print("Par mois :", {m: round(statistics.mean(v for t, v in points if t[:7] == m)) for m in sorted({t[:7] for t, _ in points})})
    if "--dry" not in sys.argv:
        (c.ROOT / "estimation.json").write_text(json.dumps(est, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
