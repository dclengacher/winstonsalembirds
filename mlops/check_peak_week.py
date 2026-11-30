import sqlite3
from datetime import date,timedelta
t=date.today();m=t-timedelta(days=t.weekday());last=m-timedelta(days=7)
ws=[last-timedelta(weeks=i) for i in range(25,-1,-1)]
c=sqlite3.connect("/home/david/BirdNET-Pi/scripts/birds.db")
sp=[r[0] for r in c.execute("SELECT Com_Name FROM detections_alltime WHERE Date>=? AND Date<=? GROUP BY Com_Name HAVING COUNT(*)>=20",(ws[0].isoformat(),(last+timedelta(days=6)).isoformat()))]
cur={s:[] for s in sp};wk=[]
for w in ws:
    r=dict(c.execute("SELECT Com_Name,COUNT(*) FROM detections_alltime WHERE Date>=? AND Date<=? GROUP BY Com_Name",(w.isoformat(),(w+timedelta(days=6)).isoformat())).fetchall())
    tot=sum(r.values())
    if not tot: continue
    wk.append(w)
    for s in sp: cur[s].append(round(100*r.get(s,0)/tot,2))
print("latest week:",wk[-1])
for s in sp:
    if cur[s].index(max(cur[s]))==len(wk)-1: print(s,cur[s][-1],"%")
