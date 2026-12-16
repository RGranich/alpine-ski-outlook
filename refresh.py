"""Cloud refresh: national Swiss forecasts + Open-Meteo fallback + SLF snow.
Writes docs/forecast.json only after validation. No credential required in this release.
Run python refresh.py --no-swiss for a lightweight fallback test.
"""
import csv, datetime as dt, io, json, math, re, sys, time
from pathlib import Path
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
TZ=ZoneInfo("Europe/Zurich")
ROOT=Path(__file__).resolve().parent
OUT=ROOT/"docs"/"forecast.json"
# Coordinates/elevation verified in uploaded Swiss and French station catalogues.
RESORTS=[
    ("verbier","Verbier","CH",46.0836,7.281067,2457,"3:446","ATT2","Lac des Vaux",2550),
    ("faucille","Col de la Faucille / Monts Jura","FR",46.378833,6.019333,1002,None,None,None,None),
    ("zermatt","Zermatt","CH",45.983644,7.785944,3129,"1:866","GOR2","Gornergratsee",2953),
    ("wengen","Wengen","CH",46.584189,7.959164,2060,"1:4270","LHO2","Russisprung",2150),
    ("flaine","Flaine","FR",46.002833,6.697167,1611,None,None,None,None)]
SWISS="https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-local-forecasting/items"
SLF="https://measurement-api.slf.ch/public/api/imis/daily-snow"
OM="https://api.open-meteo.com/v1/forecast"
PARAMS={"tre200h0":"temp","fu3010h0":"wind","fu3010h1":"gust","nprohihs":"high","nprolohs":"low","npromths":"mid","sre000h0":"sun_min","rre150h0":"precip_mm","zprfr0hs":"freeze"}
def number(v):
    try:
        x=float(v)
        return x if math.isfinite(x) else None
    except (ValueError,TypeError): return None
def fetch(url,params=None):
    if params: url+=("&" if "?" in url else "?")+urlencode(params)
    for i in range(3):
        try:
            with urlopen(Request(url,headers={"User-Agent":"AlpineSkiOutlook/1.0 (non-commercial weather dashboard)"}),timeout=90) as r:
                return r.read()
        except Exception:
            if i==2: raise
            time.sleep(2**i)
def get_json(url,params=None): return json.loads(fetch(url,params))
def avg(a): return round(sum(a)/len(a),1) if a and all(x is not None for x in a) else None
def total(a): return round(sum(a),2) if a and all(x is not None for x in a) else None
def limits(a,fn): return fn(a) if a and all(x is not None for x in a) else None
def swiss_data(now):
    q={"limit":100,"datetime":(now-dt.timedelta(hours=12)).isoformat().replace("+00:00","Z")+"/"+now.isoformat().replace("+00:00","Z")}
    url=SWISS; runs={}; seen=set()
    for _ in range(100):
        obj=get_json(url,q); q=None
        for feature in obj["features"]:
            for k,v in feature.get("assets",{}).items():
                href=v.get("href","")
                m=re.search(r"\.(\d{12})\.([a-z0-9]+)\.csv(?:$|\?)",href) or re.search(r"\.(\d{12})\.([a-z0-9]+)\.csv$",k)
                if m and m[2] in PARAMS and href:
                    runs.setdefault(m[1],{})[m[2]]=urljoin(url,href)
        nxt=next((x.get("href") for x in obj.get("links",[]) if x.get("rel")=="next"),None)
        if not nxt: break
        url=urljoin(url,nxt)
        if url in seen: raise ValueError("STAC pagination loop")
        seen.add(url)
    else: raise ValueError("STAC pagination limit")
    run=next((k for k in sorted(runs,reverse=True) if set(PARAMS)<=runs[k].keys()),None)
    if not run: raise ValueError("No complete MeteoSwiss issue")
    issue=dt.datetime.strptime(run,"%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
    if now-issue>dt.timedelta(hours=12): raise ValueError("Stale Swiss issue")
    target={r[6] for r in RESORTS if r[6]}; out={k:{} for k in target}
    for code,key in PARAMS.items():
        data=fetch(runs[run][code]).decode("latin-1")
        dialect=csv.Sniffer().sniff(data[:4096],delimiters=";,\t")
        reader=csv.DictReader(io.StringIO(data),dialect=dialect)
        fields={k.strip().lower():k for k in reader.fieldnames or []}
        stamp=next((fields[k] for k in ("date","reference_timestamp","timestamp") if k in fields),None)
        if not stamp or not {"point_id","point_type_id",code}<=fields.keys(): raise ValueError("Swiss schema")
        for row in reader:
            p=row[fields["point_type_id"]].strip()+":"+row[fields["point_id"]].strip()
            if p not in target: continue
            t=dt.datetime.strptime(row[stamp].strip(),"%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
            if t<issue: continue
            local=t.astimezone(TZ).strftime("%Y-%m-%dT%H:%M")
            v=number(row[fields[code]])
            if key in ("low","mid","high"): v=round(v*100,1) if v is not None and 0<=v<=1 else None
            out[p].setdefault(local,{})[key]=v
    return issue.isoformat(),out
def open_meteo(lat,lon,elev):
    fields={"cloud_cover":"cloud","snowfall":"snow_cm","freezing_level_height":"freeze","temperature_2m":"temp","wind_speed_10m":"wind","wind_gusts_10m":"gust","sunshine_duration":"sun_min","precipitation":"precip_mm"}
    j=get_json(OM,{"latitude":lat,"longitude":lon,"elevation":elev,"timezone":"Europe/Zurich","forecast_days":8,"hourly":",".join(fields),"daily":"snowfall_sum","models":"best_match"})
    units={"cloud_cover":"%","snowfall":"cm","freezing_level_height":"m","temperature_2m":"°C","wind_speed_10m":"km/h","wind_gusts_10m":"km/h","sunshine_duration":"s","precipitation":"mm"}
    if any(j["hourly_units"].get(k)!=v for k,v in units.items()) or j["daily_units"].get("snowfall_sum")!="cm": raise ValueError("Unexpected Open-Meteo units")
    h=j["hourly"]; times=h["time"]; rows={}
    if any(len(h[k])!=len(times) for k in fields): raise ValueError("Hourly length mismatch")
    for i,t in enumerate(times):
        row={v:number(h[k][i]) for k,v in fields.items()}
        if row["sun_min"] is not None: row["sun_min"]/=60
        rows[t]=row
    if len(j["daily"]["time"])!=len(j["daily"]["snowfall_sum"]): raise ValueError("Daily length mismatch")
    snow={k:number(v) for k,v in zip(j["daily"]["time"],j["daily"]["snowfall_sum"])}
    return rows,snow
def slf_history(data,code,label,alt,today):
    if not code: return None
    records={}
    for x in data:
        if x.get("station_code")!=code: continue
        d=str(x.get("measure_date",""))[:10]
        try: date=dt.date.fromisoformat(d)
        except ValueError: continue
        if date>today: continue
        v=number(x.get("HN_1D")); h=number(x.get("HS"))
        records[d]={"date":d,"snow_cm":v if v is not None and v>=0 else None,"depth_cm":h if h is not None and h>=0 else None}
    if not records: return None
    dates=sorted(records,reverse=True); latest=dt.date.fromisoformat(dates[0])
    days=[records.get((latest-dt.timedelta(days=i)).isoformat(),{"date":(latest-dt.timedelta(days=i)).isoformat(),"snow_cm":None,"depth_cm":None}) for i in range(7)]
    positive=next((x for x in days if x["snow_cm"] is not None and x["snow_cm"]>0),None)
    return {"station":label,"code":code,"elevation":alt,"date":latest.isoformat(),"age_days":(today-latest).days,"last_positive":positive,"last_snow_age_days":(today-dt.date.fromisoformat(positive["date"])).days if positive else None,"days":days,"depth_cm":days[0]["depth_cm"],"totals_cm":{str(n*24):total([x["snow_cm"] for x in days[:n]]) for n in (1,2,3)}}
def summarize(now,days,config,om,snow,swiss,issue,slf):
    id,name,country,lat,lon,alt,point,code,label,salt=config
    r={"id":id,"name":name,"country":country,"elevation":alt,"location_note":("Mijoux station, not the ski summit" if id=="faucille" else "Flaine SAPC station, not the ski summit" if id=="flaine" else "Mountain forecast point"),"weather":{},"observation":slf_history(slf,code,label,salt,now.astimezone(TZ).date())}
    for d in days:
        blocks=[]
        for start in (8,10,12,14):
            stamps=[d+"T%02d:00"%h for h in range(start,start+2)]
            s=[swiss.get(t,{}) for t in stamps]
            o=[om.get(t,{}) for t in stamps]
            # A complete Swiss block takes precedence. No mixed source within a cloud block.
            layers=[[v.get(k) for k in ("low","mid","high")] for v in s]
            good=all(all(v is not None for v in a) for a in layers)
            cloud=avg([max(a) for a in layers]) if good else avg([v.get("cloud") for v in o])
            # Cloud and freezing level are instantaneous samples at start and start+1.
            # Hourly accumulations/means are end-labelled: start+1 and start+2.
            ends=[d+"T%02d:00"%h for h in range(start+1,start+3)]
            se=[swiss.get(t,{}) for t in ends]
            oe=[om.get(t,{}) for t in ends]
            a=se if good else oe
            inst=s if good else o
            blocks.append({"start":start,"cloud":cloud,"cloud_source":"MeteoSwiss max layer proxy" if good else "Open-Meteo total cloud","cloud_models":{"meteoswiss_max_layer":avg([max(x) for x in layers]) if good else None,"open_meteo_total":avg([x.get("cloud") for x in o])},"temp":avg([x.get("temp") for x in (se if good else o)]),"freeze":avg([x.get("freeze") for x in inst]),"wind":avg([x.get("wind") for x in (se if good else o)]),"gust":limits([x.get("gust") for x in a],max),"sun_min":total([x.get("sun_min") for x in a]),"sun_models":{"meteoswiss":total([x.get("sun_min") for x in se]),"open_meteo":total([x.get("sun_min") for x in oe])},"issue":issue if good else None})
        # Forecast snow is a full local calendar-day estimate, independent of cloud source.
        v=snow.get(d)
        r["weather"][d]={"blocks":blocks,"snow_cm":v if v is not None and v>=0 else None,"snow_source":"Open-Meteo best_match model estimate"}
    return r
def main():
    now=dt.datetime.now(dt.timezone.utc); today=now.astimezone(TZ).date()
    days=[(today+dt.timedelta(days=i)).isoformat() for i in range(7)]
    errors=[]; issue=None; swiss={}
    if "--no-swiss" in sys.argv: errors.append("MeteoSwiss bypassed for time-limited fallback; using Open-Meteo forecast")
    if "--no-swiss" not in sys.argv:
        try: issue,swiss=swiss_data(now)
        except Exception as e: errors.append("MeteoSwiss unavailable: "+type(e).__name__)
    try: slf=get_json(SLF,{"period_in_days":7})
    except Exception as e: slf=[]; errors.append("SLF unavailable: "+type(e).__name__)
    resorts=[]
    for cfg in RESORTS:
        try: om,snow=open_meteo(cfg[3],cfg[4],cfg[5])
        except Exception as e: om={};snow={};errors.append(cfg[0]+": Open-Meteo unavailable: "+type(e).__name__)
        resorts.append(summarize(now,days,cfg,om,snow,swiss.get(cfg[6],{}),issue,slf))
    if not any(b["cloud"] is not None for r in resorts for d in r["weather"].values() for b in d["blocks"]):
        raise SystemExit("No valid forecast data; retaining last good file")
    result={"generated_utc":now.isoformat(),"days":days,"resorts":resorts,"warnings":errors,"swiss_issue":issue,"version":2}
    OUT.parent.mkdir(exist_ok=True)
    tmp=OUT.with_suffix(".tmp");tmp.write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),encoding="utf-8");tmp.replace(OUT)
    print("Forecast generated:",len(resorts),"resorts;",len(errors),"source warnings")
if __name__=="__main__":main()
