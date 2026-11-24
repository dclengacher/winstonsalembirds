"""/mesh-status — live lab notebook for the meshlab exp2 experiment.

Reads ~/mesh/exp2.db (written by meshlab's exp2.py) READ-ONLY, plus
~/mesh/experiments/segments.csv (where each node was, when) and
~/mesh/model/wx_splits.json (weekly weather model from meshlab's wx_model.py).

Sections:
1. Fixed link H4 -> Rak2: schematic map (distance + bearing only, no
   coordinates) and a metrics table: all home-only data, then the two weather
   splits that best separate return-link SNR.
2. Field tests: street map of every exchange with a roaming node (T1000/Rak1),
   animated over time, with a delivery heat grid and a per-spot table.
   PRIVACY: the home station's coordinates never leave the server. Points
   within HIDE_M of home are dropped and home is drawn as a fuzzy, offset circle.
3. Battery chart and the per-cycle exchange table.
"""
import csv
import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from flask import Blueprint, render_template

bp = Blueprint("mesh_status", __name__)
DB = "/home/david/mesh/exp2.db"
SEG = "/home/david/mesh/experiments/segments.csv"
SPLITS = "/home/david/mesh/model/wx_splits.json"
TABLE_CYCLES = 15
NODE_IDS = {"H4": "!1ba2a430", "Rak2": "!054f6fbf", "T1000": "!c1ce9509", "Rak1": "!2344b302"}
ROAMERS = {"T1000": "t1000", "Rak1": "rak1"}          # node name -> segments.csv column
HOME_VALS = {"home", "home_on", "off", "yard_20ft_lower_30ft_N", "yard_20ft_lower_30ft_W",
             "home_indoors_unknown_spot"}
HIDE_M = 350            # drop map points closer than this to home
FUZZ_R = 550            # radius of the fuzzy home circle (m)
FUZZ_OFF = (170, -120)   # fixed offset of that circle's centre (m north, m east)
FLOOR_DB = -17.5        # Long Moderate decode floor
FALLBACK_SPLITS = [dict(var="hum", label="Humidity", unit="%", cut=92),
                   dict(var="temp_f", label="Temperature", unit="°F", cut=62)]
# Spots with no usable GPS fix: (segment, node or None) -> (lat, lon, approximate?)
SPOT_OVERRIDE = {("S02", "T1000"): (36.07563, -80.24534, False),   # car, 43 Park Blvd
                 ("S21", None): (36.0935, -80.2545, True),         # Joymongers
                 ("S25", None): (36.1045, -80.2462, True)}         # Wise Man Brewing
SPOT_NAMES = {"evening_3node": "Swaim's / car", "overnight_2node": "Car, Park Blvd",
              "brewery": "Brewery (S)", "under_rak2": "Under Rak2", "old_salem": "Old Salem",
              "swaims_with_user": "Swaim's", "swaims_repeat": "Swaim's (repeat)",
              "joymongers": "Joymongers", "finnegans_fiddlin": "Finnegan's / Fiddlin' Fish",
              "wiseman": "Wise Man Brewing", "spot_A_west": "Spot A (W)",
              "spot_B_sw": "Spot B (SW)", "spot_C_south": "Spot C (S)"}
PLACE_NAMES = {"swaims": "Swaim's", "car_moonroof_43_park_blvd": "Car, Park Blvd"}


# ---------------------------------------------------------------- helpers
def _rows(con, sql, args=()):
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []


def _snrs(text):
    out = []
    for v in (text or "").split(","):
        try:
            out.append(float(v))
        except ValueError:
            out.append(None)
    return out if text else []


def _fmt_snrs(text):
    vals = _snrs(text)
    return " · ".join("?" if v is None else f"{v:g}" for v in vals) if vals else "–"


def _median(v):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def _pct(v):
    v = [x for x in v if x is not None]
    return round(100 * sum(v) / len(v)) if v else None


def _r(x, d=1):
    return None if x is None else round(x, d) if d else round(x)


def _dist_m(a, b):
    dy = (a[0] - b[0]) * 111_195
    dx = (a[1] - b[1]) * 111_195 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dx, dy)


def _bearing(a, b):
    dy = b[0] - a[0]
    dx = (b[1] - a[1]) * math.cos(math.radians(a[0]))
    deg = (math.degrees(math.atan2(dx, dy)) + 360) % 360
    return deg, ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg + 22.5) // 45) % 8]


def _segments():
    segs = []
    try:
        with open(SEG) as f:
            for r in csv.DictReader(f):
                r["start_iso"] = r["start"].replace(" ", "T")
                r["end_iso"] = (r["end"] or "2100-01-01 00:00").replace(" ", "T")
                segs.append(r)
    except OSError:
        pass
    return segs


def _seg_at(segs, ts):
    for s in segs:
        if s["start_iso"] <= ts < s["end_iso"]:
            return s
    return None


def _splits():
    try:
        with open(SPLITS) as f:
            js = json.load(f)
        return js.get("splits", [])[:2] or FALLBACK_SPLITS, js
    except (OSError, ValueError):
        return FALLBACK_SPLITS, None


# ---------------------------------------------------------------- section 1
def _fixed_link(con, segs, positions):
    """H4 -> Rak2, home-only periods: schematic + metrics by weather split."""
    home_ok = lambda s: (s and s["rak2"] == "uncsa_catwalk" and s["rak1"] in HOME_VALS
                         and s["t1000"] in HOME_VALS)
    cyc = {}
    for c, ts, dl, lat, rssi, t, h, p in _rows(
            con, "SELECT cycle, ts, delivered, latency_s, ack_rssi, temp_f, hum, pres_in "
                 "FROM sends WHERE dest_name='Rak2'"):
        if home_ok(_seg_at(segs, ts)):
            cyc[c] = dict(ts=ts, delivered=dl, lat=lat, rssi=rssi, temp_f=t, hum=h, pres_in=p,
                          hour=int(ts[11:13]), tr_ok=None, out=None, back=None)
    for c, ok, ro, so, rb, sb in _rows(
            con, "SELECT cycle, ok, route_out, snr_out, route_back, snr_back FROM traceroutes "
                 "WHERE dest_name='Rak2'"):
        if c in cyc:
            cyc[c]["tr_ok"] = ok
            if ok and ro == "H4 > Rak2" and rb == "Rak2 > H4":
                o, b = _snrs(so), _snrs(sb)
                cyc[c]["out"], cyc[c]["back"] = (o[0] if o else None), (b[-1] if b else None)

    def summarise(label, recs):
        out_, back_ = [r["out"] for r in recs], [r["back"] for r in recs]
        asym = [r["out"] - r["back"] for r in recs if r["out"] is not None and r["back"] is not None]
        mb = _median(back_)
        return dict(label=label, n=len(recs), deliv=_pct([r["delivered"] for r in recs]),
                    tr=_pct([r["tr_ok"] for r in recs]), lat=_r(_median([r["lat"] for r in recs])),
                    out=_r(_median(out_)), back=_r(mb), asym=_r(_median(asym)),
                    margin=_r(mb - FLOOR_DB) if mb is not None else None,
                    rssi=_r(_median([r["rssi"] for r in recs]), None))

    recs = list(cyc.values())
    splits, meta = _splits()
    rows = [dict(group="All home-only data", **summarise("All", recs))]
    for s in splits:
        v, cut, u = s["var"], s["cut"], s.get("unit", "")
        cut_s = f"{cut:g}"
        le = [r for r in recs if r.get(v) is not None and r[v] <= cut]
        gt = [r for r in recs if r.get(v) is not None and r[v] > cut]
        rows.append(dict(group=s["label"], split=True, r2=s.get("r2"), **summarise(f"≤ {cut_s}{u}", le)))
        rows.append(dict(group=s["label"], split=True, r2=s.get("r2"), **summarise(f"> {cut_s}{u}", gt)))

    h4, rak2 = positions.get("H4"), positions.get("Rak2")
    geo = None
    if h4 and rak2:
        d = _dist_m(h4, rak2)
        deg, compass = _bearing(h4, rak2)
        geo = dict(km=round(d / 1000, 2), mi=round(d / 1609.34, 2), deg=round(deg), compass=compass)
    return dict(rows=rows, geo=geo, all=rows[0], floor=FLOOR_DB,
                fitted=meta.get("fitted") if meta else None, model_n=meta.get("n") if meta else None)


# ---------------------------------------------------------------- section 2
def _field(con, segs, positions):
    """Every exchange with a roaming node while it was away from home."""
    h4 = positions.get("H4")
    fixes = defaultdict(list)                      # node -> [(ts, lat, lon)]
    for ts, node, la, lo in _rows(con, "SELECT ts, node, lat, lon FROM positions "
                                       "WHERE lat IS NOT NULL ORDER BY ts"):
        fixes[node].append((ts, la, lo))
    seg_by_id = {s["segment_id"]: s for s in segs}

    spot_cache = {}

    def spot(seg, name):
        key = (seg["segment_id"], name)
        if key in spot_cache:
            return spot_cache[key]
        res = None
        for k in (key, (seg["segment_id"], None)):
            if k in SPOT_OVERRIDE:
                la, lo, approx = SPOT_OVERRIDE[k]
                res = (la, lo, approx)
                break
        if res is None:
            cands = [name] + ([n for n in ROAMERS if n != name
                               and seg[ROAMERS[n]] == seg[ROAMERS[name]]])
            for n in cands:
                pts = [(la, lo) for ts, la, lo in fixes[NODE_IDS[n]]
                       if seg["start_iso"] <= ts < seg["end_iso"]
                       and (not h4 or _dist_m((la, lo), h4) > HIDE_M)]
                if pts:
                    res = (_median([p[0] for p in pts]), _median([p[1] for p in pts]), False)
                    break
        spot_cache[key] = res
        return res

    def nearest_fix(name, ts, max_s=150):
        t0 = datetime.fromisoformat(ts)
        best = None
        for fts, la, lo in fixes[NODE_IDS[name]]:
            dt = abs((datetime.fromisoformat(fts) - t0).total_seconds())
            if dt <= max_s and (best is None or dt < best[0]):
                best = (dt, la, lo)
        return best[1:] if best else None

    traces = {(c, n): (ok, rb) for c, n, ok, rb in _rows(
        con, "SELECT cycle, dest_name, ok, route_back FROM traceroutes WHERE dest_name IN ('T1000','Rak1')")}
    points, by_spot = [], defaultdict(list)
    for c, ts, name, dl in _rows(con, "SELECT cycle, ts, dest_name, delivered FROM sends "
                                      "WHERE dest_name IN ('T1000','Rak1') ORDER BY ts"):
        seg = _seg_at(segs, ts)
        if not seg or seg["segment_id"] in ("S00", "S01") or seg[ROAMERS[name]] in HOME_VALS:
            continue
        moving = seg["include"] != "yes" or "transit" in seg["location_tag"]
        loc = nearest_fix(name, ts) if moving else spot(seg, name)
        if not loc:
            continue
        la, lo = loc[0], loc[1]
        if h4 and _dist_m((la, lo), h4) <= HIDE_M:
            continue
        ok, rb = traces.get((c, name), (None, None))
        p = dict(t=ts[5:16].replace("T", " "), day=ts[:10], node=name, lat=round(la, 5),
                 lon=round(lo, 5), ok=dl, tr=ok, seg=seg["segment_id"], moving=moving,
                 spot=SPOT_NAMES.get(seg["location_tag"], seg["location_tag"].replace("_", " ")),
                 path=(rb or "").replace(" > ", " → ") if ok else "")
        points.append(p)
        if not moving:
            split = seg["rak1"] != seg["t1000"]           # nodes parked at different places
            key = (seg["segment_id"], name if split else None)
            if split:
                p["spot"] = PLACE_NAMES.get(seg[ROAMERS[name]], p["spot"])
            by_spot[key].append((p, loc, rb if ok else None))

    spots = []
    for (sid, who), items in by_spot.items():
        seg = seg_by_id[sid]
        locs = [it[1] for it in items]
        la, lo = _median([l[0] for l in locs]), _median([l[1] for l in locs])
        paths = Counter(it[2] for it in items if it[2])
        spots.append(dict(seg=sid, name=items[0][0]["spot"] + (f" ({who})" if who else ""), day=seg["start"][:10],
                          time=f'{seg["start"][11:16]}–{(seg["end"] or "now")[11:16]}',
                          mi=round(_dist_m((la, lo), h4) / 1609.34, 2) if h4 else None,
                          approx=any(len(l) > 2 and l[2] for l in locs),
                          n=len(items), deliv=_pct([it[0]["ok"] for it in items]),
                          tr=_pct([it[0]["tr"] for it in items]),
                          path=paths.most_common(1)[0][0].replace(" > ", " → ") if paths else "–",
                          lat=round(la, 5), lon=round(lo, 5)))
    spots.sort(key=lambda s: s["day"] + s["time"])

    fuzz = None
    if h4:
        fuzz = dict(lat=round(h4[0] + FUZZ_OFF[0] / 111_195, 4),
                    lon=round(h4[1] + FUZZ_OFF[1] / (111_195 * math.cos(math.radians(h4[0]))), 4),
                    r=FUZZ_R)
    rak2 = positions.get("Rak2")
    return dict(points=points, spots=spots, fuzz=fuzz,
                rak2=dict(lat=round(rak2[0], 4), lon=round(rak2[1], 4)) if rak2 else None,
                days=sorted({p["day"] for p in points}))


# ---------------------------------------------------------------- page
@bp.route("/mesh-status")
def mesh_status():
    now = datetime.now()
    since48 = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    err, table, batt, link, field = None, [], {}, None, None
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        segs = _segments()

        positions = {}
        for name in ("H4", "Rak2"):
            pts = _rows(con, "SELECT lat, lon FROM positions WHERE node=? AND lat IS NOT NULL",
                        (NODE_IDS[name],))
            if pts:
                positions[name] = (_median([p[0] for p in pts]), _median([p[1] for p in pts]))

        link = _fixed_link(con, segs, positions)
        field = _field(con, segs, positions)

        for name, ts, b_ in _rows(con, "SELECT dest_name, ts, batt FROM telemetry WHERE ok=1 AND ts>=? "
                                       "ORDER BY ts", (since48,)):
            batt.setdefault(name, []).append(dict(t=ts[5:16].replace("T", " "), b=min(b_, 100) if b_ else None))

        cyc = [r[0] for r in _rows(con, "SELECT DISTINCT cycle FROM traceroutes ORDER BY cycle DESC LIMIT ?",
                                   (TABLE_CYCLES,))]
        if cyc:
            q = ",".join("?" * len(cyc))
            rows = defaultdict(dict)
            for c, name, ts, ok, ro, so, rb, sb in _rows(
                    con, f"SELECT cycle, dest_name, ts, ok, route_out, snr_out, route_back, snr_back "
                         f"FROM traceroutes WHERE cycle IN ({q})", cyc):
                rows[(c, name)].update(ts=ts, tr_ok=ok,
                                       path_out=ro if ok else "–", snr_out=_fmt_snrs(so),
                                       path_back=rb if ok else "–", snr_back=_fmt_snrs(sb))
            for c, name, ts, dl, lat, snr, rssi in _rows(
                    con, f"SELECT cycle, dest_name, ts, delivered, latency_s, ack_snr, ack_rssi "
                         f"FROM sends WHERE cycle IN ({q})", cyc):
                r = rows[(c, name)]
                r.setdefault("ts", ts)
                r.update(delivered=dl, lat=lat, ack_snr=snr, ack_rssi=rssi)
            for (c, name), r in sorted(rows.items(), key=lambda kv: kv[1].get("ts", ""), reverse=True):
                r.update(cycle=c, name=name, time=r.get("ts", "")[11:16])
                table.append(r)
        con.close()
    except Exception as e:
        err = str(e)
    return render_template("mesh_status.html", table=table, batt=batt, link=link, field=field,
                           err=err, updated=now.strftime("%H:%M:%S"))
