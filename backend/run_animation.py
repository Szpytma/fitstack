"""Your training year as one self-contained animated HTML page.

Run from `backend/` with the venv interpreter:

    .venv\\Scripts\\python.exe run_animation.py      # Windows
    .venv/bin/python run_animation.py               # macOS / Linux

Read-only towards Garmin. Tracks are cached in FITSTACK_STATE_DIR/runs, so an
interrupted download resumes and later runs only fetch what is new. Cache and
page stay outside the repo on purpose: they hold location data.

The page shows your runs on a real street map. The start and end of every run
are cut (--trim metres), which hides your address only roughly. The cache holds
the full tracks: do not share it. Map tiles come from OpenStreetMap, so its
servers see which areas you load; --no-map skips that.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import random
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from app.config import settings
from app.providers.garmin import GarminProvider

PAGE = 100
AREA_KM = 40  # runs starting within this distance of each other share a map
MAX_POINTS = 300  # per run, in the page
MAX_AREAS = 12
ZREF = 17
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"


def list_activities(client: Any, kind: str, since: str | None) -> list[dict[str, Any]]:
    """All activities of one Garmin category, subtypes included, oldest first."""
    runs: dict[int, dict[str, Any]] = {}
    start = 0
    while True:
        page = client.get_activities(start, PAGE, activitytype=kind) or []
        for a in page:
            if a.get("activityId"):
                runs[a["activityId"]] = a
        start += len(page)
        print(f"\r{kind}: {len(runs)}", end="", flush=True)
        oldest = (page[-1].get("startTimeLocal") or "") if page else ""
        if len(page) < PAGE or (since and oldest and oldest[:10] < since):
            break
        time.sleep(0.5)
    print()
    out = [r for r in runs.values() if not since or (r.get("startTimeLocal") or "")[:10] >= since]
    return sorted(out, key=lambda r: r.get("startTimeLocal") or "")


def parse_track(details: dict[str, Any]) -> list[list[float]]:
    """[[seconds, lat, lon], ...] from Garmin's activity-details payload."""
    idx = {
        m["key"]: m["metricsIndex"]
        for m in details.get("metricDescriptors") or []
        if "key" in m and "metricsIndex" in m
    }
    i_lat, i_lon = idx.get("directLatitude"), idx.get("directLongitude")
    # Explicit None checks: index 0 is a valid column.
    i_t, scale = idx.get("directTimestamp"), 0.001
    if i_t is None:
        i_t, scale = idx.get("sumElapsedDuration"), 1.0
    if i_lat is None or i_lon is None or i_t is None:
        return []
    rows = []
    for row in details.get("activityDetailMetrics") or []:
        m = row.get("metrics") or []
        if len(m) <= max(i_lat, i_lon, i_t):
            continue
        lat, lon, t = m[i_lat], m[i_lon], m[i_t]
        if lat is None or lon is None or t is None or (lat == 0 and lon == 0):
            continue
        rows.append([t * scale, lat, lon])
    rows.sort(key=lambda r: r[0])
    t0 = rows[0][0] if rows else 0
    return [[round(t - t0, 1), round(la, 6), round(lo, 6)] for t, la, lo in rows]


def fetch_tracks(client: Any, runs: list[dict[str, Any]], cache: Path, pause: float) -> None:
    """Download missing tracks. Stops early, keeping the cache, if Garmin objects."""
    todo = [
        r for r in runs
        if r.get("hasPolyline") is not False and not (cache / f"{r['activityId']}.json").exists()
    ]
    if not todo:
        return
    print(f"To download: {len(todo)} (Ctrl+C is safe, it resumes from there)")
    failures = 0
    for n, run in enumerate(todo, 1):
        aid = run["activityId"]
        try:
            details = client.get_activity_details(str(aid), maxchart=2000, maxpoly=0) or {}
            failures = 0
        except GarminConnectTooManyRequestsError:
            print("\nGarmin is rate-limiting. Run again in an hour to fetch the rest.")
            return
        except GarminConnectConnectionError as e:
            failures += 1
            print(f"\nSkipped {aid}: {e}")
            if failures >= 5:
                print("Five errors in a row, stopping the download.")
                return
            continue
        except KeyboardInterrupt:
            print("\nStopped, using what is already downloaded.")
            return
        tmp = cache / f"{aid}.tmp"
        tmp.write_text(json.dumps(parse_track(details)), encoding="utf-8")
        tmp.replace(cache / f"{aid}.json")
        print(f"\rDownloaded {n}/{len(todo)}", end="", flush=True)
        try:
            time.sleep(pause)
        except KeyboardInterrupt:
            print("\nStopped, using what is already downloaded.")
            return
    print()


def metres(a: list[float], b: list[float]) -> float:
    """Equirectangular distance between two [t, lat, lon] points."""
    x = math.radians(b[2] - a[2]) * math.cos(math.radians((a[1] + b[1]) / 2))
    return 6371000 * math.hypot(x, math.radians(b[1] - a[1]))


def zone_offset(cache: Path) -> tuple[float, float]:
    """Random (share of radius, bearing), drawn once and kept.

    Many runs from one door leave a visible round hole in the map. Centred on
    the start it would mark the door exactly, so the circle is shifted.
    """
    path = cache / "zone.json"
    if not path.exists():
        path.write_text(json.dumps([random.uniform(0.4, 0.8), random.uniform(0, 2 * math.pi)]))
    share, bearing = json.loads(path.read_text())
    return share, bearing


def trim_ends(
    track: list[list[float]], radius: float, offset: tuple[float, float]
) -> list[list[float]]:
    """Drop the track until it first leaves a circle containing the start, same at the end."""
    if radius <= 0 or not track:
        return track

    def centre(p: list[float]) -> list[float]:
        north = offset[0] * radius * math.cos(offset[1]) / 111320
        east = offset[0] * radius * math.sin(offset[1]) / 111320 / math.cos(math.radians(p[1]))
        return [p[0], p[1] + north, p[2] + east]

    first, last = centre(track[0]), centre(track[-1])
    i = next((k for k, p in enumerate(track) if metres(first, p) > radius), len(track))
    j = next((k for k in range(len(track) - 1, -1, -1) if metres(last, track[k]) > radius), -1)
    return track[i : j + 1]


def world(lat: float, lon: float) -> tuple[float, float]:
    """Web-Mercator pixels at zoom ZREF."""
    n = 256 * 2**ZREF
    y = math.asinh(math.tan(math.radians(lat)))
    return (lon + 180) / 360 * n, (1 - y / math.pi) / 2 * n


class Tiles:
    """OpenStreetMap tiles, cached on disk. Gives up quietly after a failure."""

    def __init__(self, cache: Path, enabled: bool) -> None:
        self.cache, self.ok = cache, enabled
        cache.mkdir(parents=True, exist_ok=True)

    def get(self, z: int, x: int, y: int) -> str | None:
        path = self.cache / f"{z}_{x}_{y}.png"
        if not path.exists():
            if not self.ok:
                return None
            try:
                # urllib, not curl_cffi: on Windows the latter fails when the path
                # to its CA file has characters outside the ANSI code page.
                req = urllib.request.Request(
                    TILE_URL.format(z=z, x=x, y=y),
                    headers={"User-Agent": "FitStack/0.3 (+https://github.com/Szpytma/fitstack)"},
                )
                with urllib.request.urlopen(req, timeout=20) as r:
                    content = r.read()
            except Exception as e:  # noqa: BLE001 - the map is optional
                print(f"\nNo map ({e}). Carrying on without it.")
                self.ok = False
                return None
            path.write_bytes(content)
            time.sleep(0.1)
        return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()

    def square(self, cx: float, cy: float, side: float, max_px: int) -> dict[str, Any]:
        """Tiles covering a square given in ZREF pixels."""
        z = ZREF
        while z > 2 and side / 2 ** (ZREF - z) > max_px:
            z -= 1
        z = min(z, 17)
        f = 2 ** (ZREF - z)
        px = math.ceil(side / f)
        left, top = round(cx / f - px / 2), round(cy / f - px / 2)
        out = []
        for ty in range(top // 256, (top + px) // 256 + 1):
            for tx in range(left // 256, (left + px) // 256 + 1):
                uri = self.get(z, tx, ty)
                if uri:
                    out.append([tx * 256 - left, ty * 256 - top, uri])
        print(".", end="", flush=True)
        return {"x": left * f, "y": top * f, "s": px * f, "n": px, "t": out}


def span_of(pts: list[list[float]], cut: float) -> tuple[float, float, float]:
    """Centre and radius of the points, leaving out the outermost share `cut`."""
    xs, ys = sorted(p[0] for p in pts), sorted(p[1] for p in pts)
    i, j = round((len(xs) - 1) * cut), round((len(xs) - 1) * (1 - cut))
    r = math.hypot(xs[j] - xs[i], ys[j] - ys[i]) / 2
    return (xs[i] + xs[j]) / 2, (ys[i] + ys[j]) / 2, max(r, 600.0)


def build_data(
    runs: list[dict[str, Any]], cache: Path, trim: float, tiles: Tiles
) -> dict[str, Any]:
    offset = zone_offset(cache)
    areas: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    for run in runs:
        km = (run.get("distance") or 0) / 1000
        date = (run.get("startTimeLocal") or "")[:10]
        if km <= 0 or len(date) != 10:
            continue
        item: dict[str, Any] = {
            "d": date, "km": round(km, 2), "a": -1, "p": None,
            "s": round(run.get("movingDuration") or run.get("duration") or 0),
            "e": round(run.get("elevationGain") or 0),
        }
        out.append(item)
        path = cache / f"{run['activityId']}.json"
        if not path.exists():
            continue
        track = trim_ends(json.loads(path.read_text(encoding="utf-8")), trim, offset)
        if len(track) < 10:
            continue
        step = max(1, math.ceil(len(track) / MAX_POINTS))
        track = track[::step] + ([track[-1]] if (len(track) - 1) % step else [])
        area = next((a for a in areas if metres(a["ref"], track[0]) < AREA_KM * 1000), None)
        if area is None:
            area = {"ref": track[0], "names": {}, "runs": []}
            areas.append(area)
        if run.get("locationName"):
            n = run["locationName"]
            area["names"][n] = area["names"].get(n, 0) + 1
        area["runs"].append(item)
        pts, d = [], 0.0
        for k, p in enumerate(track):
            d += metres(track[k - 1], p) if k else 0
            x, y = world(p[1], p[2])
            pts.append([round(x), round(y), 0, d])
        for p in pts:
            p[3] = round(p[3] / (d or 1), 4)
        item["p"] = pts

    # Only the most used places get their own map; the rest still counts in the totals.
    areas.sort(key=lambda a: -len(a["runs"]))
    maps: dict[str, Any] = {}
    shown = []
    print("Maps: ", end="", flush=True)
    for i, a in enumerate(areas[:MAX_AREAS]):
        x, y, r = span_of([p for q in a["runs"] for p in q["p"]], 0.02)
        for q in a["runs"]:
            q["a"] = i
        maps[f"a{i}"] = tiles.square(x, y, 2 * r / 0.94 * 1.04, 1500 if i == 0 else 800)
        names = a["names"]
        shown.append({"name": max(names, key=names.get) if names else f"Place {i + 1}", "x": x, "y": y, "r": r})
    # The longest run of each year closes that year's film on a map of its own.
    for year in sorted({q["d"][:4] for q in out if q["p"]}):
        best = max((q for q in out if q["p"] and q["d"].startswith(year)), key=lambda q: q["km"])
        x, y, r = span_of(best["p"], 0)
        best["m"] = f"b{year}"
        maps[best["m"]] = tiles.square(x, y, 2 * r / 0.76 * 1.12, 1400)
    print()
    return {"areas": shown, "maps": maps, "runs": out}


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>My year in training</title>
<style>
@font-face{font-family:"Barlow Condensed";font-weight:500;src:url(data:font/woff2;base64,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) format("woff2");unicode-range:U+0100-02FF,U+1E00-1EFF}
@font-face{font-family:"Barlow Condensed";font-weight:600;src:url(data:font/woff2;base64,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) format("woff2");unicode-range:U+0100-02FF,U+1E00-1EFF}
@font-face{font-family:"Barlow Condensed";font-weight:500;src:url(data:font/woff2;base64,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) format("woff2");unicode-range:U+0000-00FF,U+2000-206F,U+20AC}
@font-face{font-family:"Barlow Condensed";font-weight:600;src:url(data:font/woff2;base64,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) format("woff2");unicode-range:U+0000-00FF,U+2000-206F,U+20AC}

*{box-sizing:border-box}[hidden]{display:none!important}
html,body{margin:0;height:100%;background:#0c0d0f;color:#f2f0ec;font:16px/1.4 "Barlow Condensed",system-ui,sans-serif;color-scheme:dark}
body{display:flex;flex-direction:column;height:100dvh}
#stage{flex:1;min-height:0;position:relative}
canvas{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%)}
#bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;width:100%;max-width:560px;margin:auto;padding:8px 14px 12px}
#bar>*{min-width:0}
button,select{font:500 18px "Barlow Condensed",system-ui,sans-serif;color:inherit;background:#1d1f23;border:1px solid #3a3d43;border-radius:6px;padding:0 14px;min-height:44px;cursor:pointer}
#bar button,#bar select{padding:0 12px}
#play{background:#ff5a1f;border-color:#ff5a1f;color:#160600;font-weight:600;width:92px}
#seek{flex:1 1 60px;min-height:44px;accent-color:#ff5a1f}
:focus-visible{outline:3px solid #fff;outline-offset:2px}
#msg{flex-basis:100%;color:#ffb199}#msg:empty{display:none}
</style></head><body>
<div id="stage"><canvas id="c" role="img" aria-label="Animated year of training: a turning ring of days, a map of runs and running totals"></canvas></div>
<div id="bar"><button id="play">Pause</button><input id="seek" type="range" min="0" max="1000" value="0" aria-label="Progress"><select id="year" aria-label="Year"></select><button id="rec">Save video</button><button id="load">Load my runs</button><input id="file" type="file" accept=".html,text/html" hidden><div id="msg" role="status"></div></div>
<script>
let DEMO=false,DATA;
/*DATA*/
const $=id=>document.getElementById(id),cv=$('c'),g=cv.getContext('2d');
// Everything is drawn in a fixed 1080x1920 frame, so the video is always vertical.
const W=1080,H=1920,CX=540,CY=730,R=322,OR='255,90,31',BG='#0c0d0f',INK='#f2f0ec',DIM='#9a9ca2';
const F=(w,s)=>`${w} ${s}px "Barlow Condensed",system-ui,sans-serif`;
const MON=['January','February','March','April','May','June','July','August','September','October','November','December'],SH=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const num=(v,n=0)=>v.toLocaleString('en-GB',{minimumFractionDigits:n,maximumFractionDigits:n,useGrouping:true});
const hm=s=>{const m=Math.round(s/60);return Math.floor(m/60)+'h '+String(m%60).padStart(2,'0')+'m'};
const cl=(v,a=0,b=1)=>Math.max(a,Math.min(b,v)),ease=t=>t<.5?4*t*t*t:1-Math.pow(-2*t+2,3)/2;
let year,runs,best,T,time=0,playing=true,last=0,recorder=null,stopAt=0,ring,maxKm,maps={};
let layer=document.createElement('canvas'),lg=layer.getContext('2d'),layArea=-1,layN=0,passes=new Map();
// How a finished route looks after 1, 2-4, 5-11 and 12+ passes over the same spot.
const HEAT=[['rgba(255,90,31,.38)',1],['rgba(255,104,36,.85)',1.15],['rgb(255,158,62)',1.4],['rgb(255,226,158)',1.7]];

// Pale OpenStreetMap tiles become a quiet night map: roads light, land dark, water blue.
function night(x,n){
  const d=x.getImageData(0,0,n,n),v=d.data;
  for(let i=0;i<v.length;i+=4){
    const r=v[i],G=v[i+1],b=v[i+2],lo=Math.min(r,G,b),hi=Math.max(r,G,b),L=.3*r+.59*G+.11*b;
    let c=20+(235-L)*.22;if(c<20)c=20;
    const road=cl((lo-243)/9),warm=cl((r-b-45)/50)*cl((r-205)/25),water=cl((b-r-18)/30)*cl((L-150)/40),park=cl((G-r-8)/20)*cl((G-b-8)/20);
    let a=[c,c+1,c+4];const mix=(q,t)=>{a=a.map((z,k)=>z+(q[k]-z)*t)};
    mix([20,31,26],park*.8);mix([18,34,52],water);mix([78,81,88],road);mix([120,120,124],warm);
    v[i]=a[0];v[i+1]=a[1];v[i+2]=a[2];
  }
  x.putImageData(d,0,0);
}
async function getMap(k){
  if(maps[k])return;const m=maps[k]={};const s=DATA.maps[k];if(!s||!s.t.length)return;
  const c=document.createElement('canvas');c.width=c.height=s.n;const x=c.getContext('2d',{willReadFrequently:true});
  x.fillStyle='#f2efe9';x.fillRect(0,0,s.n,s.n);
  await Promise.all(s.t.map(q=>new Promise(r=>{const i=new Image();i.onload=()=>{x.drawImage(i,q[0],q[1]);r()};i.onerror=r;i.src=q[2]})));
  night(x,s.n);m.c=c;
}
const box=(ps)=>{let a=1e12,b=1e12,c=-1e12,d=-1e12;for(const p of ps){if(p[0]<a)a=p[0];if(p[0]>c)c=p[0];if(p[1]<b)b=p[1];if(p[1]>d)d=p[1]}return{x:(a+c)/2,y:(b+d)/2,r:Math.hypot(c-a,d-b)/2||1}};

function heat(r,s,f,lw,cell){
  const P=r.p.map(p=>[(p[0]-s.x)*f,(p[1]-s.y)*f]),seen=new Set(),key=(x,y)=>Math.round(x/cell)*1e5+Math.round(y/cell);
  let lv=-1;
  for(let j=1;j<P.length;j++){
    const[a,b]=[P[j-1],P[j]],n=Math.max(1,Math.ceil(Math.hypot(b[0]-a[0],b[1]-a[1])/cell));
    for(let k=0;k<n;k++){
      const at=u=>[a[0]+(b[0]-a[0])*u/n,a[1]+(b[1]-a[1])*u/n],m=at(k+.5),q=key(m[0],m[1]);
      if(!seen.has(q)){seen.add(q);passes.set(q,(passes.get(q)||0)+1)}
      const c=passes.get(q),L=c>11?3:c>4?2:c>1?1:0;
      if(L!==lv){if(lv>=0)lg.stroke();lv=L;lg.beginPath();lg.moveTo(...at(k));lg.strokeStyle=HEAT[L][0];lg.lineWidth=lw*HEAT[L][1]}
      lg.lineTo(...at(k+1));
    }
  }
  if(lv>=0)lg.stroke();
}
function stroke(r,share,cam,styles){
  const P=r.p,X=p=>[(p[0]-cam.x)*cam.k+CX,(p[1]-cam.y)*cam.k+CY];let e=X(P[0]);
  g.beginPath();g.moveTo(...e);
  for(let j=1;j<P.length;j++){
    if(P[j][3]>share){const a=P[j-1],b=P[j],u=(share-a[3])/((b[3]-a[3])||1);e=X([a[0]+(b[0]-a[0])*u,a[1]+(b[1]-a[1])*u]);g.lineTo(...e);break}
    e=X(P[j]);g.lineTo(...e)}
  g.lineJoin=g.lineCap='round';for(const[c,w]of styles){g.strokeStyle=c;g.lineWidth=w;g.stroke()}
  return e;
}
function mapDraw(key,cam,alpha){
  const s=DATA.maps[key],m=maps[key];if(!s||!m||!m.c)return;
  g.globalAlpha=alpha;g.drawImage(m.c,(s.x-cam.x)*cam.k+CX,(s.y-cam.y)*cam.k+CY,s.s*cam.k,s.s*cam.k);g.globalAlpha=1;
}
function text(s,x,y,w,z,c,al='left'){g.font=F(w,z);g.fillStyle=c;g.textAlign=al;g.fillText(s,x,y)}
const ICE='#9fd4f5',ORC=`rgb(${OR})`,DAY=864e5,BEAT=.5;
const HOOK=2,TURN=2,FIN=5.5,OUT=4;
const run01=(t,a,d)=>cl((t-a)/d);
let segs,gym,evs,turnAt,days,yStart,home,totKm,totGym,peak;
function build(y){
  year=y;yStart=Date.UTC(y,0,1);days=(Date.UTC(y+1,0,1)-yStart)/DAY;
  const dn=d=>(Date.UTC(+d.slice(0,4),+d.slice(5,7)-1,+d.slice(8,10))-yStart)/DAY,mine=r=>r.d.startsWith(y);
  runs=DATA.runs.filter(mine).map(r=>({...r,n:dn(r.d),mo:+r.d.slice(5,7)-1})).sort((a,b)=>a.n-b.n);
  gym=DATA.gym.filter(mine).map(r=>({...r,n:dn(r.d),mo:+r.d.slice(5,7)-1})).sort((a,b)=>a.n-b.n);
  totKm=runs.reduce((s,r)=>s+r.km,0);totGym=gym.reduce((s,r)=>s+r.s,0);
  const cnt={};runs.forEach(r=>{if(r.a>=0)cnt[r.a]=(cnt[r.a]||0)+1});home=+(Object.keys(cnt).sort((a,b)=>cnt[b]-cnt[a])[0]??-1);
  const M=[...Array(12)].map((_,m)=>({m,km:0,rs:0,gs:0,runs:runs.filter(r=>r.mo===m)}));
  runs.forEach(r=>{M[r.mo].km+=r.km;M[r.mo].rs+=r.s});gym.forEach(r=>M[r.mo].gs+=r.s);
  peak=M.reduce((a,b)=>b.km>a.km?b:a);const end=Math.max(runs.length?runs[runs.length-1].mo:0,gym.length?gym[gym.length-1].mo:0);
  // Each month is one of three chapters, by how its training time splits.
  let act=0;M.forEach(q=>{const all=q.rs+q.gs,s=all?q.gs/all:-1;if(all)act=s>.85?0:s>.45?1:2;q.act=act});
  segs=[];let t=HOOK;turnAt=-1;
  for(const q of M.slice(0,end+1)){
    const d0=(Date.UTC(y,q.m,1)-yStart)/DAY,d1=(Date.UTC(y,q.m+1,1)-yStart)/DAY;
    if(q.act>0&&turnAt<0&&segs.some(s=>s.act===0)){turnAt=t;t+=TURN}
    // Split the month wherever the place changes, so dates only ever move forward.
    const parts=[];let cur=segs.length?segs[segs.length-1].a:home;
    if(q.act>0){for(const r of q.runs)if(r.a>=0){const l=parts[parts.length-1];if(!l||l.a!==r.a)parts.push({a:r.a,f:r.n,l:r.n});else l.l=r.n}}
    if(!parts.length)parts.push({a:q.act>0?(cur>=0?cur:home):-1,f:d0,l:d1});
    parts.forEach((p,i)=>{p.d0=i?(parts[i-1].l+p.f)/2+.5:d0;if(i)parts[i-1].d1=p.d0});parts[parts.length-1].d1=d1;
    const len=q.act?2+1.5*q.km/(peak.km||1):1.5;
    for(const p of parts){const w=Math.max(parts.length>1?1:1.5,Math.round(len*(p.d1-p.d0)/(d1-d0)/BEAT)*BEAT);segs.push({...p,m:q.m,act:q.act,t0:t,t1:t+w});t+=w}
  }
  const z=segs[segs.length-1],lastDay=Math.max(...runs.concat(gym).map(r=>r.n));if(lastDay+1>z.d0)z.d1=Math.min(z.d1,lastDay+1);
  const when=n=>{const s=segs.find(s=>n<s.d1)||segs[segs.length-1];return s.t0+(n-s.d0)/(s.d1-s.d0)*(s.t1-s.t0)};
  gym.forEach(r=>{r.t=when(r.n);r.e=r.t+.25});
  runs.forEach(r=>{const i=segs.findIndex(s=>r.n<s.d1),s=segs[i<0?segs.length-1:i],nx=segs[segs.indexOf(s)+1];
    r.t=when(r.n);r.e=r.t+1.1;
    if(!nx||nx.a!==s.a){r.t=Math.min(r.t,s.t1-.55);r.e=Math.min(r.e,s.t1-.1)}});
  const gps=runs.filter(r=>r.p);best=gps.length?gps.reduce((a,b)=>b.km>a.km?b:a):null;
  T={best:t,end:best?t+FIN:t};T.all=T.end+OUT;
  ring=new Map();const put=(r,k)=>{const o=ring.get(r.n)||{g:0,r:0,t:1e9};o[k]+=r.s;o.t=Math.min(o.t,r.t);ring.set(r.n,o)};
  gym.forEach(r=>put(r,'g'));runs.forEach(r=>put(r,'r'));
  maxKm=Math.max(3600,...[...ring.values()].map(o=>o.g+o.r));
  new Set(segs.map(s=>s.a)).forEach(a=>a>=0&&getMap('a'+a));if(home>=0)getMap('a'+home);if(best)getMap(best.m||'a'+best.a);
  layArea=-1;time=0;
}
function settle(area,t){
  if(area!==layArea||t<layN){const s=DATA.maps['a'+area];layer.width=layer.height=s?s.n:1;layArea=area;passes=new Map();
    layer.q=runs.filter(r=>r.p&&r.a===area).sort((a,b)=>a.e-b.e);layer.i=0}
  layN=t;const s=DATA.maps['a'+area];if(!s)return;
  const f=s.n/s.s;lg.lineJoin=lg.lineCap='round';const lw=2.6*f*(DATA.areas[area].r/.94/R),cell=lw*3.2;
  while(layer.i<layer.q.length&&layer.q[layer.i].e<=t)heat(layer.q[layer.i++],s,f,lw,cell);
}
// CrossFit months have no map: every session adds one ring, like plates on a bar.
function plates(t,open){
  const done=gym.filter(r=>r.t<=t&&r.t<(turnAt<0?1e9:turnAt)),N=Math.max(24,gym.filter(r=>r.t<(turnAt<0?1e9:turnAt)).length),step=(R-60)/N;
  g.lineCap='butt';
  done.forEach((r,i)=>{const u=ease(run01(t,r.t,.35)),rad=(46+step*(i+.5))*(1+open*2.2)+(1-u)*26,last=i===done.length-1;
    g.globalAlpha=u*(1-open)*(last?1:Math.max(.35,.85-(done.length-1-i)*.04));g.strokeStyle=last?'#fff':ICE;g.lineWidth=Math.max(1.6,step*(last?.7:.34));g.beginPath();g.arc(CX,CY,rad,0,7);g.stroke()});
  g.globalAlpha=1-open;g.fillStyle='#24272c';g.beginPath();g.arc(CX,CY,34,0,7);g.fill();g.globalAlpha=1;
}
function draw(){
  const t=time,hook=t<HOOK,turn=turnAt>=0&&t>=turnAt&&t<turnAt+TURN,fin=best&&t>=T.best&&t<T.end,out=t>=T.end;
  let i=segs.findIndex(s=>t<s.t1);if(i<0)i=segs.length-1;const s=segs[i];
  let dnow=hook?0:t>=s.t1?s.d1:s.d0+Math.max(0,t-s.t0)/(s.t1-s.t0)*(s.d1-s.d0);dnow=Math.min(dnow,s.d1-.01);
  let km=0,n=0,gs=0,gn=0;
  runs.forEach(r=>{const w=ease(run01(t,r.t,r.e-r.t));km+=r.km*w;n+=w>.5});gym.forEach(r=>{const w=run01(t,r.t,.25);gs+=r.s*w;gn+=w>.5});
  g.setTransform(cv.width/W,0,0,cv.height/H,0,0);g.fillStyle=BG;g.fillRect(0,0,W,H);

  // Dial
  g.save();g.beginPath();g.arc(CX,CY,R,0,7);g.clip();g.fillStyle='#131518';g.fillRect(CX-R,CY-R,2*R,2*R);
  let hide=0;const area=out||hook?home:s.a,A=area>=0?DATA.areas[area]:null;
  if(fin){
    const u=(t-T.best)/FIN,c=box(best.p),p0=ease(cl(u*1.5)),cam={x:c.x,y:c.y,k:R*.76/c.r*(.82+.18*p0)};
    mapDraw(best.m||'a'+best.a,cam,1);
    const p=stroke(best,ease(cl((u-.1)/.6)),cam,[[`rgba(${OR},.16)`,26],[`rgba(${OR},.3)`,14],[ORC,6.5]]);
    if(u<.72){g.fillStyle='#fff';g.beginPath();g.arc(p[0],p[1],9,0,7);g.fill()}
    hide=Math.max(1-run01(t,T.best,.4),run01(t,T.end-.3,.3));
  }else if(A&&(!turn||t>turnAt+.7)){
    // The camera keeps creeping in, and lands softly at every month.
    const from=turn?turnAt+.7:s.t0,push=turn?1.25-.25*ease(run01(t,turnAt+.7,1.3)):1+(hook?0:.035*Math.exp(-(t-from)*5)),
      cam={x:A.x,y:A.y,k:R*.94/A.r*push*(out?1:1+.05*cl((t-HOOK)/(T.best-HOOK)))};
    mapDraw('a'+area,cam,1);settle(area,out||hook?1e9:t);
    const q=DATA.maps['a'+area];if(q)g.drawImage(layer,(q.x-cam.x)*cam.k+CX,(q.y-cam.y)*cam.k+CY,q.s*cam.k,q.s*cam.k);
    if(!out&&!hook)for(const r of runs)if(r.p&&r.a===area&&t>=r.t&&t<r.e+.5){
      const v=ease(run01(t,r.t,r.e-r.t)),al=1-run01(t,r.e,.5);g.globalAlpha=al;
      const e=stroke(r,v,cam,[[`rgba(${OR},.16)`,16],[ORC,5]]);if(v<1){g.fillStyle='#fff';g.beginPath();g.arc(e[0],e[1],7,0,7);g.fill()}g.globalAlpha=1}
    const pv=segs[i-1],nx=segs[i+1];
    if(hook)hide=run01(t,1.1,.7);else if(out)hide=1-run01(t,T.end,.4);else if(!turn){
      if(pv&&pv.a!==s.a&&pv.a>=0)hide=1-run01(t,s.t0,.25);
      if(nx?nx.a!==s.a:!!best)hide=Math.max(hide,run01(t,s.t1-.2,.2))}
  }else if(out&&gym.length&&!A)plates(1e9,0);
  if(hide>0){g.fillStyle=BG;g.globalAlpha=cl(hide);g.fillRect(CX-R,CY-R,2*R,2*R);g.globalAlpha=1}
  if(!fin&&!out&&!hook){
    if(turn){const o=run01(t,turnAt+.3,.9);
      if(t<=turnAt+.7){}plates(t,ease(o))}
    else if(s.a<0)plates(t,0)}
  g.restore();

  // The year ring turns so that today is always under the pointer
  let turnBy=dnow;
  if(hook)turnBy=-days*(1-ease(cl((t-.7)/1.2)))*1;
  if(fin)turnBy=dnow+(best.n-dnow)*ease(run01(t,T.best,.9));
  if(out)turnBy=(best?best.n:dnow)*(1-ease(run01(t,T.end,1)));
  const ang=d=>(d-turnBy)/days*2*Math.PI-Math.PI/2;
  const mark=(d,a,b,w,c)=>{const q=ang(d),x=Math.cos(q),y=Math.sin(q);g.strokeStyle=c;g.lineWidth=w;g.beginPath();g.moveTo(CX+x*a,CY+y*a);g.lineTo(CX+x*b,CY+y*b);g.stroke()};
  g.lineCap='butt';for(let d=0;d<days;d+=3)mark(d,R+18,R+22,2,'#3a3d43');
  const wipe=hook?1-ease(cl((t-.7)/1.2)):1;
  for(const[d,o]of ring){
    if(hook?d/days>wipe:!fin&&!out&&o.t>t)continue;
    const up=hook||fin||out?1:ease(run01(t,o.t,.3)),k=76/maxKm,a=R+18,dim=fin&&d!==best.n,x=o.g?(8+o.g*k)*up:0,z=o.r?(8+o.r*k)*up:0;
    if(x)mark(d,a,a+x,4.8,dim?'#3f5563':ICE);if(z)mark(d,a+x,a+x+z,fin&&!dim?8:4.8,dim?'#6b3220':ORC)}
  g.textBaseline='middle';
  for(let m=0;m<12;m++){const q=ang((Date.UTC(year,m,15)-yStart)/DAY),on=!hook&&!out&&m===(fin?best.mo:s.m);
    text(SH[m],CX+Math.cos(q)*(R+134),CY+Math.sin(q)*(R+126),on?600:500,34,on?INK:'#858890','center')}
  g.textBaseline='alphabetic';
  if(!out){g.fillStyle=INK;g.beginPath();g.moveTo(CX,CY-R-8);g.lineTo(CX-11,CY-R+12);g.lineTo(CX+11,CY-R+12);g.fill()}

  // Words. Kept clear of the areas Instagram covers: the bottom and the lower right.
  if(!segs.length)return;const G=DATA.gymName,names=[G,G+' + running','Running'],L=80;
  const slide=(str,x,y,w,z,c,t0)=>{const u=ease(run01(t,t0,.35));g.save();g.beginPath();g.rect(0,y-z*.92,W,z*1.2);g.clip();text(str,x,y+(1-u)*z,w,z,c);g.restore()};
  const pair=(x,a,b,c)=>{g.fillStyle=c;g.fillRect(x,1512,8,72);text(a,x+24,1536,500,34,DIM);text(b,x+24,1584,600,48,INK)};
  const big=(v,unit,c)=>{text(v,L-8,1452,600,220,INK);const w=g.measureText(v).width;text(unit,L+w+14,1452,600,80,c)};
  if(hook){slide(gym.length&&runs.length?'My year in training':'My year in running',L,250,600,72,INK,-1);text(String(year),L-8,1452,600,300,INK);}
  else if(turn){
    const w=DATA.turn.split('|');slide(w[0],L,1330,600,112,INK,turnAt+.25);if(w[1])slide(w[1],L,1452,600,112,ORC,turnAt+.6);
    text(year,W-L,250,500,72,DIM,'right');
  }else{
    let chg=s.t0;for(let j=i;j>0&&segs[j-1].act===s.act;j--)chg=segs[j-1].t0;
    const head=fin?'Longest run':out?(gym.length&&runs.length?'My year in training':'My year in running'):names[s.act];
    slide(head,L,250,600,72,fin||s.act===2&&!out?ORC:out||s.act===1?INK:ICE,fin?T.best:out?T.end:chg);text(year,W-L,250,500,72,DIM,'right');
    if(fin){
      const u=ease(cl(((t-T.best)/FIN-.1)/.6)),pc=Math.round(best.s/best.km);
      text(best.d.slice(8,10).replace(/^0/,'')+' '+MON[best.mo],L,1270,600,64,INK);big(num(best.km*u,1),'km',ORC);
      pair(L,'Time',hm(best.s*u),ORC);pair(L+330,'Pace',Math.floor(pc/60)+':'+String(pc%60).padStart(2,'0')+' /km',ORC);
    }else{
      if(!out){
        // Ticking date: day flips, month slides in
        const d=new Date(yStart+Math.floor(dnow)*DAY),dd=String(d.getUTCDate());
        g.font=F(600,88);const dw=g.measureText('30').width;text(dd,L+dw,1275,600,88,INK,'right');slide(MON[s.m],L+dw+20,1275,600,88,INK,s.m?segs.find(q=>q.m===s.m).t0:-1);
        g.font=F(600,88);const mw=g.measureText(MON[s.m]).width,x=L+dw+mw+48;
        if(s.m===peak.m&&s.act)text('Biggest month',x,1272,500,40,ORC);else if(s.act&&A&&DATA.areas.length>1&&s.a!==home)text(A.name,x,1272,500,40,ORC);
      }else text('Total',L,1270,600,64,INK);
      if(s.act===0&&!out){big(num(gs/3600),'h',ICE);pair(L,'Sessions',num(gn),ICE);if(km>=1)pair(L+330,'Running',num(km)+' km',ORC)}
      else{big(num(km),'km',ORC);pair(L,'Runs',num(n),ORC);if(gym.length)pair(L+330,G,num(gs/3600)+' h',ICE)}
    }
  }
  const credit=DEMO?'Sample routes, invented city':Object.values(DATA.maps).some(m=>m.t.length)&&(A||fin)?'Map: © OpenStreetMap contributors':'';
  if(credit)text(credit,L,1650,500,28,'#85888f');
}
function frame(now){
  const dt=Math.min((now-last)/1000,.1);last=now;
  if(playing){time=Math.min(T.all,time+dt);$('seek').value=time/T.all*1000;if(time>=T.all){setPlay(false);if(recorder)stopAt=now+800}}
  draw();if(stopAt&&now>stopAt){stopAt=0;recorder&&recorder.stop()}
  requestAnimationFrame(frame);
}
function size(){
  if(recorder)return;const r=$('stage').getBoundingClientRect(),k=Math.min(r.width/W,r.height/H),d=Math.min(devicePixelRatio||1,3);
  cv.style.width=W*k+'px';cv.style.height=H*k+'px';const z=Math.min(1,k*d);cv.width=Math.round(W*z/2)*2;cv.height=Math.round(H*z/2)*2;
}
function setPlay(v){playing=v;$('play').textContent=v?'Pause':'Play'}
function open(d){
  DATA=d;maps={};const ys=[...new Set(d.runs.concat(d.gym).map(r=>r.d.slice(0,4)))].sort().reverse();$('year').length=0;
  ys.forEach(y=>$('year').add(new Option(y,y)));
  build(+ys[0]);setPlay(true);
}
$('play').onclick=()=>{if(!playing&&time>=T.all)time=0;setPlay(!playing)};
$('seek').oninput=e=>{setPlay(false);time=e.target.value/1000*T.all};
$('year').onchange=e=>{build(+e.target.value);setPlay(true)};
$('load').hidden=!DEMO;$('rec').hidden=DEMO||!(window.MediaRecorder&&cv.captureStream);
$('load').onclick=()=>$('file').click();
// Reads a page made by run_animation.py. The file never leaves this browser.
$('file').onchange=async e=>{
  const f=e.target.files[0];e.target.value='';if(!f)return;
  try{const l=(await f.text()).split('\n').find(x=>x.startsWith('DATA=')),d=JSON.parse(l.slice(5).trim().replace(/;$/,''));
    if(!d.runs.length||!d.maps||!d.gym)throw 0;DEMO=false;$('msg').textContent='';open(d);
  }catch{$('msg').textContent='Unrecognised file. Create my-runs.html with the latest script.'}
};
$('rec').onclick=()=>{
  if(recorder){recorder.stop();return}
  cv.width=W;cv.height=H;
  const type=['video/mp4;codecs=avc1.640028','video/mp4;codecs=avc1.4d0028','video/mp4;codecs=avc1.42E028','video/mp4','video/webm;codecs=vp9','video/webm'].find(t=>MediaRecorder.isTypeSupported(t))||'';
  const parts=[],r=new MediaRecorder(cv.captureStream(30),{mimeType:type,videoBitsPerSecond:14e6});
  const lock=v=>['play','seek','year'].forEach(k=>$(k).disabled=v);
  r.ondataavailable=e=>parts.push(e.data);
  r.onstop=()=>{recorder=null;stopAt=0;lock(false);size();$('rec').textContent='Save video';
    const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(parts,{type:r.mimeType}));
    a.download='my-runs.'+(r.mimeType.includes('mp4')?'mp4':'webm');a.click();setTimeout(()=>URL.revokeObjectURL(a.href),10000)};
  $('msg').textContent=type.includes('avc1')?'':'This browser cannot save H.264. Use Chrome or Edge, or convert the file before posting.';
  recorder=r;lock(true);time=0;setPlay(true);$('rec').textContent='Stop';r.start();
};
const ro=new ResizeObserver(size);ro.observe($('stage'));size();open(DATA);
if(matchMedia('(prefers-reduced-motion:reduce)').matches){time=T.all;setPlay(false)}
document.fonts.load(F(600,60),'Ab').catch(()=>{});document.fonts.load(F(500,60),'Ab').catch(()=>{});
requestAnimationFrame(t=>{last=t;frame(t)});
</script></body></html>
"""


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Animate your Garmin runs.")
    ap.add_argument("--tokens", default=settings.garmin_tokenstore, help="folder holding garmin_tokens.json")
    ap.add_argument("--since", help="only runs from YYYY-MM-DD")
    ap.add_argument("--trim", type=float, default=250, help="metres to hide around start and finish")
    ap.add_argument("--pause", type=float, default=0.7, help="seconds between Garmin requests")
    ap.add_argument("--gym-name", default="CrossFit", help="what to call Garmin's Gym & Fitness Equipment")
    ap.add_argument("--turn", default="Then I started|running", help="line shown at the switch; | splits it in two")
    ap.add_argument("--no-map", action="store_true", help="skip the OpenStreetMap background")
    ap.add_argument("--no-open", action="store_true", help="do not open the browser")
    args = ap.parse_args()

    provider = GarminProvider(args.tokens)
    if not provider.is_available():
        # Tokens uploaded on the Account page live per FitStack account instead.
        found = [p.parent for p in settings.state_dir.rglob("garmin_tokens.json")]
        if len(found) == 1:
            provider = GarminProvider(str(found[0]))
        elif found:
            print("Several accounts have tokens, pass one with --tokens:", *found, sep="\n  ")
            return 1
    if not provider.is_available():
        print(f"No garmin_tokens.json in {args.tokens}. See README step 1, or pass --tokens.")
        return 1
    cache = settings.state_dir / "runs"
    cache.mkdir(parents=True, exist_ok=True)
    try:
        client = provider._login()
        runs = list_activities(client, "running", args.since)
        gym = list_activities(client, "fitness_equipment", args.since)
    except GarminConnectAuthenticationError:
        print("Garmin rejected the tokens. Log in again (README step 1).")
        return 1
    except (GarminConnectTooManyRequestsError, GarminConnectConnectionError) as e:
        print(f"\nCould not list activities: {e}")
        return 1

    fetch_tracks(client, runs, cache, args.pause)
    data = build_data(runs, cache, args.trim, Tiles(settings.state_dir / "tiles", not args.no_map))
    data["gym"] = [
        {"d": g["startTimeLocal"][:10], "s": round(g.get("duration") or 0)}
        for g in gym if g.get("startTimeLocal") and g.get("duration")
    ]
    data["gymName"], data["turn"] = args.gym_name, args.turn
    used = sum(1 for r in data["runs"] if r["p"])
    print(f"In the film: {len(data['runs'])} runs ({used} with a route), {len(data['gym'])} {args.gym_name} sessions.")
    if not used:
        return 1
    # "<" escaped so no place name can close the script tag.
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    out = settings.state_dir / "my-runs.html"
    out.write_text(TEMPLATE.replace("/*DATA*/", f"DATA={text};"), encoding="utf-8")
    print(f"Done: {out}")
    if not args.no_open:
        webbrowser.open(out.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
