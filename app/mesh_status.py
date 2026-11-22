"""/mesh-status — live lab notebook for the meshlab exp2 experiment.

Reads ~/mesh/exp2.db (written by meshlab's exp2.py) READ-ONLY.
- Node cards: 24 h message delivery, traceroute success, latest SNR, battery.
- Charts: link asymmetry (SNR leaving vs. arriving at home), hourly delivery
  with weather, battery.
- Table: one row per node per cycle, traceroute columns + message columns.
Node positions are deliberately NOT shown (the T1000 sits in David's car).
"""
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

from flask import Blueprint, render_template

bp = Blueprint("mesh_status", __name__)
DB = "/home/david/mesh/exp2.db"
NODES = ["Rak2", "T1000", "Rak1"]
TABLE_CYCLES = 15  # cycles shown in the exchange table


def _rows(con, sql, args=()):
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []  # table not created yet


def _snrs(text):
    if not text:
        return []
    out = []
    for v in text.split(","):
        try:
            out.append(float(v))
        except ValueError:
            out.append(None)
    return out


def _fmt_snrs(text):
    vals = _snrs(text)
    return " · ".join("?" if v is None else f"{v:g}" for v in vals) if vals else "–"


@bp.route("/mesh-status")
def mesh_status():
    now = datetime.now()
    since = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    since48 = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    err = None
    cards, table, asym, hourly, wx, batt = [], [], {}, {}, [], {}
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)

        # ---- node cards ----
        for name in NODES:
            n, d, lat = (_rows(con, "SELECT COUNT(*), SUM(delivered), AVG(CASE WHEN delivered=1 THEN latency_s END) "
                                    "FROM sends WHERE dest_name=? AND ts>=?", (name, since)) or [(0, 0, None)])[0]
            tn, tok = (_rows(con, "SELECT COUNT(*), SUM(ok) FROM traceroutes WHERE dest_name=? AND ts>=?",
                             (name, since)) or [(0, 0)])[0]
            last_tr = _rows(con, "SELECT route_out, snr_out, route_back, snr_back, ts FROM traceroutes "
                                 "WHERE dest_name=? AND ok=1 ORDER BY ts DESC LIMIT 1", (name,))
            b = _rows(con, "SELECT batt, volt, ts FROM telemetry WHERE dest_name=? AND ok=1 "
                           "ORDER BY ts DESC LIMIT 1", (name,))
            if not n and not tn:
                continue
            cards.append(dict(
                name=name,
                deliv=round(100 * (d or 0) / n) if n else None, n=n,
                tr=round(100 * (tok or 0) / tn) if tn else None, tn=tn,
                lat=round(lat, 1) if lat else None,
                route_back=last_tr[0][2] if last_tr else None,
                snr_out=_fmt_snrs(last_tr[0][1]) if last_tr else "–",
                snr_back=_fmt_snrs(last_tr[0][3]) if last_tr else "–",
                batt=b[0][0] if b else None, volt=round(b[0][1], 2) if b and b[0][1] else None))

        # ---- asymmetry: first hop leaving home vs last hop arriving home ----
        for name in NODES:
            pts = []
            for ts, so, sb in _rows(con, "SELECT ts, snr_out, snr_back FROM traceroutes "
                                         "WHERE dest_name=? AND ok=1 AND ts>=? ORDER BY ts", (name, since)):
                o, b_ = _snrs(so), _snrs(sb)
                pts.append(dict(t=ts[11:16], out=o[0] if o else None, back=b_[-1] if b_ else None))
            if pts:
                asym[name] = pts

        # ---- hourly delivery + weather ----
        hours = []
        for hr, name, rate in _rows(con, "SELECT substr(ts,1,13), dest_name, AVG(delivered) FROM sends "
                                         "WHERE ts>=? GROUP BY 1,2 ORDER BY 1", (since,)):
            if hr not in hours:
                hours.append(hr)
            hourly.setdefault(name, {})[hr] = round(100 * rate)
        hourly = {n: [v.get(h) for h in hours] for n, v in hourly.items()}
        wxd = {hr: (t, h) for hr, t, h in _rows(con, "SELECT substr(ts,1,13), AVG(temp_f), AVG(hum) FROM sends "
                                                     "WHERE ts>=? GROUP BY 1", (since,))}
        wx = dict(labels=[h[11:13] + ":00" for h in hours],
                  temp=[round(wxd.get(h, (None, None))[0] or 0, 1) or None for h in hours],
                  hum=[round(wxd.get(h, (None, None))[1] or 0) or None for h in hours])

        # ---- battery ----
        for name, ts, b_ in _rows(con, "SELECT dest_name, ts, batt FROM telemetry WHERE ok=1 AND ts>=? "
                                       "ORDER BY ts", (since48,)):
            batt.setdefault(name, []).append(dict(t=ts[5:16].replace("T", " "), b=min(b_, 100) if b_ else None))

        # ---- exchange table: one row per node per cycle ----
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
    return render_template("mesh_status.html", cards=cards, table=table, asym=asym,
                           hourly=hourly, wx=wx, batt=batt, err=err,
                           updated=now.strftime("%H:%M:%S"))
