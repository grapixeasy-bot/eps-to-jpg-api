import io
import os
import re
import ssl
import time
import json
import asyncio
import subprocess
import tempfile
import base64
import urllib.request
import urllib.parse
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

render_semaphore = asyncio.Semaphore(2)

ADOBE_TRACKER_CACHE = {}
CACHE_TTL = 86400

@app.get("/")
def home():
    return {"status": "EPS Converter & Adobe Analytics API is running!"}

def process_eps_sync(content: bytes) -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        eps_path = os.path.join(tmpdir, "input.eps")
        png_path = os.path.join(tmpdir, "output.png")

        with open(eps_path, "wb") as f:
            f.write(content)

        cmd = [
            "gs",
            "-dSAFER",
            "-dBATCH",
            "-dNOPAUSE",
            "-dEPSCrop",
            "-dGraphicsAlphaBits=1",
            "-dTextAlphaBits=1",
            "-sDEVICE=png16m",
            "-r36",
            f"-sOutputFile={png_path}",
            eps_path
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)

        with Image.open(png_path) as img:
            img = img.convert("RGBA")
            bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
            combined = Image.alpha_composite(bg, img).convert("RGB")
            combined.thumbnail((380, 380))

            buf = io.BytesIO()
            combined.save(buf, format="JPEG", quality=80)
            return base64.b64encode(buf.getvalue()).decode("utf-8")

@app.post("/convert-eps")
async def convert_eps(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".eps"):
        raise HTTPException(status_code=400, detail="Only .eps files are supported")

    try:
        content = await file.read()
        async with render_semaphore:
            loop = asyncio.get_event_loop()
            b64_str = await loop.run_in_executor(None, process_eps_sync, content)

        return {"preview": f"data:image/jpeg;base64,{b64_str}"}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def download_html_with_fallback(target_url: str) -> str:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache"
    }

    # Attempt 1: Direct request
    try:
        req = urllib.request.Request(target_url, headers=headers)
        with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            if '"id"' in html and len(html) > 5000:
                return html
    except Exception:
        pass

    # Attempt 2: Fallback via AllOrigins proxy if Render IP is blocked
    try:
        proxy_url = f"https://api.allorigins.win/get?url={urllib.parse.quote(target_url)}"
        req = urllib.request.Request(proxy_url, headers={"User-Agent": headers["User-Agent"]})
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            html = data.get("contents", "")
            if html and len(html) > 5000:
                return html
    except Exception:
        pass

    # Attempt 3: Fallback via CodeTabs proxy
    proxy_url_2 = f"https://api.codetabs.com/v1/proxy?quest={urllib.parse.quote(target_url)}"
    req = urllib.request.Request(proxy_url_2, headers={"User-Agent": headers["User-Agent"]})
    with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="ignore")

def fetch_adobe_sync(mode: str, query: str, sort: str, asset_type: str, ai_filter: str, page: str) -> dict:
    params = {"search_page": page}

    if sort == "downloads":
        params["order"] = "nb_downloads"
    elif sort == "recent":
        params["order"] = "creation"
    else:
        params["order"] = "relevance"

    if asset_type in ["vector", "photo", "illustration"]:
        params[f"filters[content_type:{asset_type}]"] = "1"

    if ai_filter == "exclude_ai":
        params["filters[generative_ai]"] = "0"
    elif ai_filter == "only_ai":
        params["filters[generative_ai]"] = "1"

    if mode == "contributor":
        if query.startswith("http"):
            base_url = query.split("?")[0]
        else:
            base_url = f"https://stock.adobe.com/contributor/{urllib.parse.quote(query)}"
        target_url = f"{base_url}?{urllib.parse.urlencode(params)}"
    else:
        if query.isdigit():
            target_url = f"https://stock.adobe.com/images/asset/{query}"
        else:
            params["k"] = query
            target_url = f"https://stock.adobe.com/search?{urllib.parse.urlencode(params)}"

    cache_key = target_url
    now = time.time()

    if cache_key in ADOBE_TRACKER_CACHE:
        cached = ADOBE_TRACKER_CACHE[cache_key]
        if now - cached["timestamp"] < CACHE_TTL:
            return cached["data"]

    html = download_html_with_fallback(target_url)

    total_results = 0
    total_match = re.search(r'"total_results"\s*:\s*(\d+)', html)
    if total_match:
        total_results = int(total_match.group(1))

    assets = []
    seen_ids = set()
    matches = re.findall(r'"id"\s*:\s*(\d+)\s*,\s*"title"\s*:\s*"([^"]+)"', html)

    for asset_id, raw_title in matches:
        if asset_id in seen_ids:
            continue
        seen_ids.add(asset_id)

        try:
            title = raw_title.encode("utf-8").decode("unicode_escape")
        except Exception:
            title = raw_title

        pos = html.find(f'"id":{asset_id}')
        if pos == -1:
            pos = html.find(f'"id": {asset_id}')
        block = html[pos:pos + 1600] if pos != -1 else ""

        dl_match = re.search(r'"nb_downloads"\s*:\s*(\d+)', block)
        view_match = re.search(r'"nb_views"\s*:\s*(\d+)', block)
        thumb_match = re.search(r'"thumbnail_url"\s*:\s*"([^"]+)"', block)
        kw_match = re.search(r'"keywords"\s*:\s*\[(.*?)\]', block)

        keywords = []
        if kw_match:
            keywords = re.findall(r'"([^"]+)"', kw_match.group(1))[:35]

        thumbnail = ""
        if thumb_match:
            thumbnail = thumb_match.group(1).replace("\\u002F", "/").replace("\\/", "/")

        assets.append({
            "id": asset_id,
            "title": title,
            "downloads": int(dl_match.group(1)) if dl_match else 0,
            "views": int(view_match.group(1)) if view_match else 0,
            "thumbnail": thumbnail,
            "keywords": keywords
        })

    result_payload = {
        "source": "Live Adobe Stock Analytics",
        "totalResults": total_results,
        "page": int(page) if page.isdigit() else 1,
        "assets": assets[:50]
    }

    if len(assets) > 0:
        ADOBE_TRACKER_CACHE[cache_key] = {
            "timestamp": now,
            "data": result_payload
        }

    return result_payload

@app.get("/track-adobe")
async def track_adobe(
    mode: str = "keyword",
    q: str = "",
    url: str = "",
    sort: str = "downloads",
    type: str = "all",
    ai: str = "all",
    page: str = "1"
):
    query = (q or url).strip()
    if not query:
        return {"source": "error", "totalResults": 0, "assets": [], "error": "Query is empty"}

    try:
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, fetch_adobe_sync, mode, query, sort, type, ai, page.strip())
        return data
    except Exception as e:
        return {"source": "error", "totalResults": 0, "assets": [], "error": str(e)}
