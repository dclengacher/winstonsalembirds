"""/mesh-status — live lab notebook for the meshlab exp2 experiment.

Reads ~/mesh/exp2.db (written by meshlab's exp2.py) READ-ONLY, plus
~/mesh/experiments/segments.csv (where each node was, when) and
~/mesh/model/wx_splits.json (weekly weather model from meshlab's wx_model.py).

Sections:
1. Fixed link H4 -> Rak2: schematic map (distance + bearing only, no
   coordinates) and a metrics table: all home-only data, then the two weather
   splits that best separate return-link SNR.
2. Field tests: street map of every exchange with a roaming node (T1000/Rak1),
   replayed as animated route arcs with a conditions box, plus a per-spot table.
   PRIVACY: the home station's coordinates never leave the server. Spots
   within HIDE_M of home are dropped and home is drawn at a public pin (HOME_PIN).
3. Rak2 battery line and the last hour of exchanges.
"""
import csv
import json
import math
import random
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from flask import Blueprint, render_template

bp = Blueprint("mesh_status", __name__)
DB = "/home/david/mesh/exp2.db"
SEG = "/home/david/mesh/experiments/segments.csv"
SPLITS = "/home/david/mesh/model/wx_splits.json"
TABLE_MINUTES = 60      # exchange table shows only the last hour
NODE_IDS = {"H4": "!1ba2a430", "Rak2": "!054f6fbf", "T1000": "!c1ce9509", "Rak1": "!2344b302"}
ROAMERS = {"T1000": "t1000", "Rak1": "rak1"}          # node name -> segments.csv column
HOME_VALS = {"home", "home_on", "off", "yard_20ft_lower_30ft_N", "yard_20ft_lower_30ft_W",
             "home_indoors_unknown_spot"}
HIDE_M = 350            # drop map points closer than this to home
HOME_PIN = (36.0846, -80.2483)   # public pin for home: on Mulberry St, not the house
RAK2_BYTE = 0xbf                 # relayNode = last byte of Rak2's id
NODE_COLORS = {"T1000": "#8e24aa", "Rak1": "#2471a3"}
SAMPLE, MAX_PER_SETUP = 0.5, 10  # route replays: share of cycles per setup per day, and cap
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



SPLIT_NOTES = {
    "hum": "Bigger than expected: damp air itself barely affects 915 MHz, so the loss most likely comes "
           "from wet leaves and roofs along the path, which absorb signal.",
    "temp_f": "Probably the same effect, not heat itself: the warm readings came on dry afternoons.",
    "hour": "Time of day mostly tracks dew and humidity overnight.",
    "pres_in": "Low pressure arrived with the rainy spells, so this mirrors humidity.",
}
POWER_GAP_DB = 8   # H4 30 dBm vs Rak2 ~22 dBm


def _quality(snr):
    if snr is None:
        return "–"
    if snr >= 0:
        return "strong"
    if snr >= -10:
        return "good"
    if snr >= -15:
        return "marginal"
    return "at risk"


def _link_insights(rows, splits):
    a = rows[0]
    out = []
    if a["deliv"] is not None:
        out.append(f"Delivery to Rak2 was {a['deliv']}% over {a['n']} tries. <b>As expected</b> for two "
                   f"fixed antennas well within range.")
    if a["asym"] is not None:
        extra = a["asym"] - POWER_GAP_DB
        out.append(f"Rak2's replies arrive {a['asym']:g} dB weaker than what it hears from home. "
                   f"<b>Mostly expected</b>: Rak2 transmits about {POWER_GAP_DB} dB less power. "
                   + (f"The extra ~{extra:.0f} dB likely comes from the home station sitting indoors "
                      f"(walls, window, nearby electronics)." if extra >= 2 else ""))
    for i, sp in enumerate(splits):
        le, gt = rows[1 + 2 * i], rows[2 + 2 * i]
        if le["back"] is None or gt["back"] is None:
            continue
        diff = gt["back"] - le["back"]
        word = "stronger" if diff > 0 else "weaker"
        days = sp.get("days_gt") if diff > 0 else sp.get("days_le")
        txt = (f"{sp['label']} {gt['label']}: return signal {abs(diff):.1f} dB {word} "
               f"({le['back']:g} vs {gt['back']:g} dB); cushion {le['margin']:g} → {gt['margin']:g} dB. "
               + SPLIT_NOTES.get(sp["var"], ""))
        if days is not None and days <= 1:
            txt += " <i>Tentative: based on a single day.</i>"
        out.append(txt)
    return out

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
                    rssi=_r(_median([r["rssi"] for r in recs]), None),
                    q_out=_quality(_median(out_)).capitalize(), q_back=_quality(mb).capitalize())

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

    insights = _link_insights(rows, splits)
    wx_take = ""
    if len(rows) >= 3 and rows[1]["margin"] is not None and rows[2]["margin"] is not None:
        lo_, hi_ = rows[1], rows[2]
        bad, good = (hi_, lo_) if hi_["margin"] < lo_["margin"] else (lo_, hi_)
        wx_take = (f"When {splits[0]['label'].lower()} is {bad['label'].replace('≤', 'at or below').replace('>', 'above')}, "
                   f"that cushion shrinks from {good['margin']:g} to {bad['margin']:g} dB.")
    h4, rak2 = positions.get("H4"), positions.get("Rak2")
    geo = None
    if h4 and rak2:
        d = _dist_m(h4, rak2)
        deg, compass = _bearing(h4, rak2)
        geo = dict(km=round(d / 1000, 2), mi=round(d / 1609.34, 2), deg=round(deg), compass=compass)
    return dict(rows=rows, geo=geo, all=rows[0], floor=FLOOR_DB, insights=insights, wx_take=wx_take,
                fitted=meta.get("fitted") if meta else None, model_n=meta.get("n") if meta else None)


# ---------------------------------------------------------------- section 2
def _hops(route, snrs, d="out"):
    names = [n.strip() for n in (route or "").split(">") if n.strip()]
    vals = _snrs(snrs)
    out = []
    for i in range(len(names) - 1):
        v = vals[i] if i < len(vals) else None
        out.append(dict(a=names[i], b=names[i + 1], ok=1, d=d, snr=None if v is None or v <= -30 else v))
    return out


def _field(con, segs, positions):
    """Stationary field setups: spot table + sampled route replays for the animation."""
    h4 = positions.get("H4")
    fixes = defaultdict(list)                      # node id -> [(ts, lat, lon)]
    for ts, node, la, lo in _rows(con, "SELECT ts, node, lat, lon FROM positions "
                                       "WHERE lat IS NOT NULL ORDER BY ts"):
        fixes[node].append((ts, la, lo))
    seg_by_id = {s["segment_id"]: s for s in segs}
    spot_cache = {}

    def spot(seg, name):
        key = (seg["segment_id"], name)
        if key not in spot_cache:
            res = None
            for k in (key, (seg["segment_id"], None)):
                if k in SPOT_OVERRIDE:
                    res = SPOT_OVERRIDE[k]
                    break
            if res is None:
                cands = [name] + [n for n in ROAMERS if n != name and seg[ROAMERS[n]] == seg[ROAMERS[name]]]
                for n in cands:
                    pts = [(la, lo) for ts, la, lo in fixes[NODE_IDS[n]]
                           if seg["start_iso"] <= ts < seg["end_iso"]
                           and (not h4 or _dist_m((la, lo), h4) > HIDE_M)]
                    if pts:
                        res = (_median([q[0] for q in pts]), _median([q[1] for q in pts]), False)
                        break
            spot_cache[key] = res
        return spot_cache[key]

    def stationary(seg, name):
        return (seg and seg["include"] == "yes" and "transit" not in seg["location_tag"]
                and seg["segment_id"] not in ("S00", "S01") and seg[ROAMERS[name]] not in HOME_VALS)

    traces = {(c, n): (ok, ro, so, rb, sb) for c, n, ok, ro, so, rb, sb in _rows(
        con, "SELECT cycle, dest_name, ok, route_out, snr_out, route_back, snr_back FROM traceroutes "
             "WHERE dest_name IN ('T1000','Rak1')")}
    by_spot, cycles = defaultdict(list), []
    for c, ts, name, dl, hum, relay, rnode, ahops, asnr, tf, pres, wind in _rows(
            con, "SELECT cycle, ts, dest_name, delivered, hum, relay_heard, relay_node, ack_hops, ack_snr, "
                 "temp_f, pres_in, wind_mph FROM sends "
                 "WHERE dest_name IN ('T1000','Rak1') ORDER BY ts"):
        seg = _seg_at(segs, ts)
        if not stationary(seg, name):
            continue
        loc = spot(seg, name)
        if not loc or (h4 and _dist_m(loc[:2], h4) <= HIDE_M):
            continue
        split = seg["rak1"] != seg["t1000"]
        place = SPOT_NAMES.get(seg["location_tag"], seg["location_tag"].replace("_", " "))
        if split:
            place = PLACE_NAMES.get(seg[ROAMERS[name]], place)
        tr = traces.get((c, name))
        ok_tr = tr[0] if tr else None
        rb = tr[3] if tr and tr[0] else None
        key = (seg["segment_id"], name if split else None)
        by_spot[key].append(dict(ok=dl, tr=ok_tr, hum=hum, loc=loc, rb=rb, place=place))
        cycles.append(dict(c=c, ts=ts, name=name, seg=seg, split=split, place=place, loc=loc,
                           dl=dl, relay=relay, rnode=rnode, ahops=ahops, asnr=asnr, tr=tr,
                           wx=dict(t=_r(tf, 0), h=_r(hum, None), p=_r(pres, 2), w=_r(wind, 0))))

    # ---- spot table
    spots = []
    for (sid, who), items in by_spot.items():
        seg = seg_by_id[sid]
        la, lo = _median([i["loc"][0] for i in items]), _median([i["loc"][1] for i in items])
        paths = Counter(i["rb"] for i in items if i["rb"])
        spots.append(dict(seg=sid, name=items[0]["place"] + (f" ({who})" if who else ""), day=seg["start"][:10],
                          time=f'{seg["start"][11:16]}–{(seg["end"] or "now")[11:16]}',
                          mi=round(_dist_m((la, lo), h4) / 1609.34, 2) if h4 else None,
                          approx=any(len(i["loc"]) > 2 and i["loc"][2] for i in items),
                          n=len(items), deliv=_pct([i["ok"] for i in items]), tr=_pct([i["tr"] for i in items]),
                          path=paths.most_common(1)[0][0].replace(" > ", " → ") if paths else "–",
                          lat=round(la, 5), lon=round(lo, 5),
                          hum=_r(_median([i["hum"] for i in items]), None),
                          via_rak2=sum(1 for i in items if i["rb"] and "Rak2" in i["rb"]),
                          answered=sum(1 for i in items if i["rb"])))
    spots.sort(key=lambda x: x["day"] + x["time"])

    # ---- route replays: one per sampled cycle
    def where(node, cyc):
        """Map position of a node during this cycle."""
        if node == "H4":
            return HOME_PIN
        if node == "Rak2":
            return positions.get("Rak2")
        if node in ROAMERS:
            if node == cyc["name"]:
                return cyc["loc"][:2]
            seg = cyc["seg"]
            if seg[ROAMERS[node]] in HOME_VALS:
                return HOME_PIN
            loc = spot(seg, node)
            return loc[:2] if loc else None
        return None

    setups = defaultdict(list)
    for cy in cycles:
        setups[(cy["seg"]["segment_id"], cy["name"] if cy["split"] else None, cy["ts"][:10])].append(cy)
    rng = random.Random(42)
    events = []
    for key, cys in setups.items():
        if not cys[0]["split"]:                   # co-located: one node per cycle, at random
            by_c = defaultdict(list)
            for cy in cys:
                by_c[cy["c"]].append(cy)
            cys = [rng.choice(v) for _, v in sorted(by_c.items())]
        k = min(MAX_PER_SETUP, max(1, math.ceil(len(cys) * SAMPLE)))
        for cy in sorted(rng.sample(cys, k), key=lambda x: x["ts"]):
            tr, name = cy["tr"], cy["name"]
            if tr and tr[0]:
                hops = _hops(tr[1], tr[2]) + _hops(tr[3], tr[4], "back")
            elif cy["dl"] and not tr:
                # no traceroute this cycle (early runs): rebuild the path from the message receipt
                via_back = cy["rnode"] == RAK2_BYTE or (cy["ahops"] or 0) >= 1
                out = ([dict(a="H4", b="Rak2", ok=1, snr=None), dict(a="Rak2", b=name, ok=1, snr=None)]
                       if cy["relay"] else [dict(a="H4", b=name, ok=1, snr=None)])
                back = ([dict(a=name, b="Rak2", ok=1, snr=None, d="back"), dict(a="Rak2", b="H4", ok=1, snr=cy["asnr"], d="back")]
                        if via_back else [dict(a=name, b="H4", ok=1, snr=cy["asnr"], d="back")])
                hops = out + back
            elif cy["relay"]:
                hops = [dict(a="H4", b="Rak2", ok=1, snr=None), dict(a="Rak2", b=name, ok=0, snr=None)]
            else:
                hops = [dict(a="H4", b=name, ok=0, snr=None)]
            shown = name if cy["split"] else "Rak1"
            seq = []
            for h in hops:
                pa, pb = where(h["a"], cy), where(h["b"], cy)
                if not pa or not pb:
                    continue
                lab = lambda n: "Home" if n == "H4" else (shown if n == name or (not cy["split"] and n in ROAMERS) else n)
                if lab(h["a"]) == lab(h["b"]):
                    continue                      # co-located pair shown as one node
                seq.append(dict(a=[round(pa[0], 5), round(pa[1], 5)], b=[round(pb[0], 5), round(pb[1], 5)],
                                ok=h["ok"], snr=h["snr"], la=lab(h["a"]), lb=lab(h["b"]), d=h.get("d", "out"),
                                color=NODE_COLORS.get(lab(h["b"]), NODE_COLORS.get(shown))))
            seg = cy["seg"]
            here = {}
            for n in ROAMERS:
                if not cy["split"] and n == "T1000":
                    here[n] = None                # co-located: drawn once, as Rak1
                elif seg[ROAMERS[n]] in HOME_VALS:
                    here[n] = None
                else:
                    loc = cy["loc"] if not cy["split"] or n == name else spot(seg, n)
                    here[n] = [round(loc[0], 5), round(loc[1], 5)] if loc else None
            if seq:
                events.append(dict(nodes=here, setup=f'{seg["segment_id"]}|{cy["ts"][:10]}', wx=cy["wx"],ts=cy["ts"], day=cy["ts"][:10], t=cy["ts"][5:16].replace("T", " "),
                                   node=shown, color=NODE_COLORS[shown], place=cy["place"],
                                   at=[round(cy["loc"][0], 5), round(cy["loc"][1], 5)], dl=cy["dl"], hops=seq))
    events.sort(key=lambda e: e["ts"])
    known = [h["snr"] for e in events for h in e["hops"] if h["snr"] is not None]
    avg = sum(known) / len(known) if known else 0
    for e in events:
        for h in e["hops"]:
            h["thick"] = 1 if h["snr"] is not None and h["snr"] >= avg else 0

    rak2 = positions.get("Rak2")
    splits, _ = _splits()
    hcut = next((sp["cut"] for sp in splits if sp["var"] == "hum"), 92)
    return dict(spots=spots, events=events, snr_avg=round(avg, 1), hum_cut=hcut, insights=_field_insights(spots),
                home=dict(lat=HOME_PIN[0], lon=HOME_PIN[1]),
                rak2=dict(lat=round(rak2[0], 4), lon=round(rak2[1], 4)) if rak2 else None,
                days=sorted({e["day"] for e in events}))


def _field_insights(spots):
    out = []
    real = [s for s in spots if s["n"] >= 4 and s["deliv"] is not None and s["mi"] is not None]
    far = [s for s in real if s["mi"] >= 0.7]
    if far:
        best, worst = max(far, key=lambda s: s["deliv"]), min(far, key=lambda s: s["deliv"])
        if best["deliv"] - worst["deliv"] >= 30:
            out.append(f"Distance alone doesn't decide it: <b>{best['name']}</b> ({best['mi']} mi) got "
                       f"{best['deliv']}%, while <b>{worst['name']}</b> ({worst['mi']} mi) got {worst['deliv']}%. "
                       f"<b>Expected</b> for radio in a city: line of sight and height matter more than miles.")
    n_far = sum(s["n"] for s in far)
    via = sum(s["via_rak2"] for s in far)
    answered = sum(s["answered"] for s in far)
    if n_far and via:
        out.append(f"At spots 0.7 mi or farther, {via} of {answered} answered traceroutes came back through Rak2. "
                   f"<b>Mildly surprising</b>: the hilltop relay, not the home station's 1 W, sets the range.")
    by_place = defaultdict(list)
    for s in real:
        by_place[s["name"].replace(" (repeat)", "").split(" (")[0]].append(s)
    for name, vis in by_place.items():
        vis = [v for v in vis if v["hum"] is not None]
        if len(vis) >= 2:
            dry, wet = min(vis, key=lambda v: v["hum"]), max(vis, key=lambda v: v["hum"])
            if wet["hum"] - dry["hum"] >= 20 and dry["deliv"] - wet["deliv"] >= 20:
                out.append(f"Same spot, different weather: <b>{name}</b> got {dry['deliv']}% at {dry['hum']}% "
                           f"humidity but {wet['deliv']}% at {wet['hum']}%. <b>Surprising</b> in size, and it matches "
                           f"the humidity effect on the fixed link above.")
    return out


# ---------------------------------------------------------------- page
@bp.route("/mesh-status")
def mesh_status():
    now = datetime.now()
    since48 = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    err, table, batt, link, field = None, [], None, None, None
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

        b = _rows(con, "SELECT ts, batt, volt FROM telemetry WHERE dest_name='Rak2' AND ok=1 "
                       "ORDER BY ts DESC LIMIT 1")
        if b:
            ts, b_, v = b[0]
            batt = dict(pct=min(b_, 100) if b_ is not None else None, volt=_r(v, 2),
                        when=datetime.fromisoformat(ts).strftime("%b %-d, %-I:%M %p"))

        since60 = (now - timedelta(minutes=TABLE_MINUTES)).isoformat(timespec="seconds")
        cyc = [r[0] for r in _rows(con, "SELECT DISTINCT cycle FROM traceroutes WHERE ts>=? ORDER BY cycle DESC",
                                   (since60,))]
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
                t_ = r.get("ts", "")
                r.update(cycle=c, name=name, time=datetime.fromisoformat(t_).strftime("%b %-d %H:%M") if t_ else "–")
                table.append(r)
        con.close()
    except Exception as e:
        err = str(e)
    return render_template("mesh_status.html", table=table, batt=batt, link=link, field=field,
                           err=err)
