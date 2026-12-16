"""Compose and submit at most one daily Alpine outlook, with a durable attempt lock."""
import datetime as dt
import json
import math
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Zurich")
URL = "https://rgranich.github.io/alpine-ski-outlook/"
ADDRESS = "rgranich@gmail.com"

def finite(v):
    return type(v) in (int, float) and math.isfinite(v)

def get_public(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={"Cache-Control":"no-cache", "User-Agent":"AlpineSkiOutlook/2.0"})
            with urlopen(req, timeout=20) as response:
                if response.status != 200:
                    raise RuntimeError("Public resource unavailable")
                return response.read()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))

def compose(data, now):
    lines = [URL]
    stamp = dt.datetime.fromisoformat(data["generated_utc"].replace("Z","+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Timestamp lacks timezone")
    age = (now - stamp).total_seconds()/3600
    today = now.date()
    days = data["days"]
    resorts = data["resorts"]
    if not days or not resorts:
        raise ValueError("Empty forecast")
    lines.append("Latest published update: " + stamp.astimezone(TZ).strftime("%d %B %Y, %H:%M %Z"))
    fresh = 0 <= age <= 12 and stamp.astimezone(TZ).date() == today and today.isoformat() in days
    if not fresh:
        lines.append("STALE DATA: today's refresh is not confirmed. No skiing opportunity selected.")
    elif stamp.astimezone(TZ).hour >= 6 and stamp.astimezone(TZ).minute >= 30:
        lines.append("Forecast is current; publication may have been delayed.")
    warnings = data.get("warnings") or []
    if warnings:
        lines.append("SOURCE WARNINGS: " + "; ".join(str(x) for x in warnings[:3]) + ("; see site for more." if len(warnings)>3 else "."))
    missing_obs, missing_weather = [], []
    candidates = []
    for resort in resorts:
        name = resort["name"]
        obs = resort.get("observation") or {}
        obsdate = obs.get("date")
        try:
            obs_age = (today - dt.date.fromisoformat(obsdate)).days
        except (TypeError, ValueError):
            obs_age = 999
        if not 0 <= obs_age <= 1 or not finite(obs.get("totals_cm",{}).get("24")):
            missing_obs.append(name)
        weather = resort.get("weather") or {}
        for i, day in enumerate(days):
            date = dt.date.fromisoformat(day)
            if date < today: continue
            w = weather.get(day) or {}
            blocks = w.get("blocks") or []
            complete = (len(blocks)==4 and sorted(b.get("start",-1) for b in blocks)==[8,10,12,14]
                        and all(finite(b.get("cloud")) and 0<=b["cloud"]<=100 for b in blocks))
            if not complete or not finite(w.get("snow_cm")):
                if name not in missing_weather: missing_weather.append(name)
            if not fresh or not complete or (date==today and now.hour>=8):
                continue
            # Require low total cloud when available; maximum-layer proxy alone is not total cloud.
            def clear(b):
                total = (b.get("cloud_models") or {}).get("open_meteo_total")
                if not finite(total) and b.get("cloud_source")=="Open-Meteo total cloud":
                    total = b["cloud"]
                return finite(total) and 0<=total<=20 and b["cloud"]<=20
            if not all(clear(b) for b in blocks): continue
            sun = [b.get("sun_min") for b in blocks]
            if not all(finite(x) and 0<=x<=120 for x in sun) or sum(sun)<360: continue
            if date==today:
                snow = obs.get("totals_cm",{}).get("24")
                if not 0<=obs_age<=1: continue
                desc = f"{snow:.1f} cm in latest SLF daily station record ending {obsdate}" if finite(snow) else ""
            elif i>0 and dt.date.fromisoformat(days[i-1])==date-dt.timedelta(days=1):
                snow = (weather.get(days[i-1]) or {}).get("snow_cm")
                desc = f"{snow:.1f} cm preceding-day modelled snowfall (not observed)" if finite(snow) else ""
            else: continue
            if finite(snow) and snow>=5:
                candidates.append((day,-snow,-sum(sun),name,desc))
    if missing_obs: lines.append("PARTIAL DATA: recent station snow missing or old for " + ", ".join(missing_obs) + ".")
    if missing_weather: lines.append("PARTIAL DATA: forecast blocks/snow missing for " + ", ".join(missing_weather) + ".")
    if candidates:
        day, _, sunlight, name, desc = min(candidates)
        lines.append(f"Potential opportunity: {name}, {day}: {desc}; daytime cloud estimates <=20%, forecast sunshine {-sunlight/60:.1f} h. Check webcams, lift openings and local conditions.")
    elif fresh:
        lines.append("No candidate meets the fresh-snow and sunshine criteria in available data.")
    return "\n\n".join(lines)

def github(method, path, payload=None):
    base = os.environ["GITHUB_API_URL"] + "/repos/" + os.environ["GITHUB_REPOSITORY"]
    req = Request(base+path, data=None if payload is None else json.dumps(payload).encode(),
                  headers={"Authorization":"Bearer "+os.environ["GH_TOKEN"],"Accept":"application/vnd.github+json","Content-Type":"application/json"},
                  method=method)
    with urlopen(req,timeout=20) as response:
        return response.status

def reserve(day):
    ref = "tags/alpine-email-attempt-"+day
    try:
        github("GET","/git/ref/"+ref)
        return None
    except HTTPError as e:
        if e.code!=404: raise
    try:
        github("POST","/git/refs",{"ref":"refs/"+ref,"sha":os.environ["GITHUB_SHA"]})
    except HTTPError as e:
        if e.code in (409,422):
            # Only treat an actual existing reference as a duplicate.
            github("GET","/git/ref/"+ref)
            return None
        raise
    return ref

def main():
    now=dt.datetime.now(TZ)
    manual=os.environ.get("GITHUB_EVENT_NAME")=="workflow_dispatch"
    dry=os.environ.get("DRY_RUN","false")=="true"
    if not manual and not dry and (now.hour,now.minute)<(6,30):
        print("Early scheduled execution; next backup can send.")
        return
    get_public(URL)  # If the site is down, fail without emailing a broken link.
    try:
        data=json.loads(get_public(URL+"forecast.json?t="+str(int(now.timestamp()))))
        message=compose(data,now)
    except Exception as e:
        print("Forecast read/validation failed:",type(e).__name__)
        message=URL+"\n\nForecast data unavailable or invalid. No reliable update timestamp or skiing recommendation."
    if dry:
        print(message)
        return
    if not os.environ.get("BREVO_API_KEY"):
        raise RuntimeError("Brevo credential missing")
    ref=reserve(now.date().isoformat())
    if ref is None:
        print("Daily email already attempted; suppressing duplicate.")
        return
    payload={"sender":{"name":"Alpine Ski Outlook","email":ADDRESS},"to":[{"email":ADDRESS}],
             "subject":"Alpine Ski Outlook | Daily update","textContent":message,
             "tags":["alpine-daily-"+now.date().isoformat()]}
    request=Request("https://api.brevo.com/v3/smtp/email",data=json.dumps(payload).encode(),
                    headers={"api-key":os.environ["BREVO_API_KEY"],"Content-Type":"application/json","Accept":"application/json"},method="POST")
    try:
        with urlopen(request,timeout=30) as response:
            result=json.load(response)
        if not result.get("messageId"):
            raise RuntimeError("Brevo response missing message ID; keep attempt lock")
    except HTTPError as e:
        # Definitive client rejection can be retried by the next scheduled run.
        if e.code in (400,401,403,404,422,429):
            github("DELETE","/git/refs/"+ref)
        raise RuntimeError(f"Brevo HTTP {e.code}; inspect run") from None
    print("Brevo accepted daily email; message ID recorded in service. Inbox delivery not verified.")

if __name__=="__main__":
    main()
