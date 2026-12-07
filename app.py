import io
import os
import re
import time
import json
import asyncio
import subprocess
import tempfile
import base64
import urllib.parse
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image
from curl_cffi import requests as cffi_requests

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
            id_match = re.search(r'/contributor/(\d+)', query)
            if id_match:
                params["creator_id"] = id_match.group(1)
            base_web_url = query.split("?")[0]
        else:
            params["creator_id"] = query
            base_web_url = f"https://stock.adobe.com/contributor/{urllib.parse.quote(query)}"
        ajax_url = f"https://stock.adobe.com/Ajax/Search?{urllib.parse.urlencode(params)}"
        web_url = f"{base_web_url}?{urllib.parse.urlencode(params)}"
    else:
        params["k"] = query
        ajax_url = f"https://stock.adobe.com/Ajax/Search?{urllib.parse.urlencode(params)}"
        web_url = f"https://stock.adobe.com/search?{urllib.parse.urlencode(params)}"

    cache_key = ajax_url
    now = time.time()

    if cache_key in ADOBE_TRACKER_CACHE:
        cached = ADOBE_TRACKER_CACHE[cache_key]
        if now - cached["timestamp"] < CACHE_TTL:
            return cached["data"]

    assets = []
    total_results = 0

    # Impersonate real Chrome 131 TLS fingerprint to bypass Akamai/Bot blocks
    with cffi_requests.Session(impersonate="chrome") as session:
        # Step 1: Hit main page first to get valid session cookies
        web_resp = session.get(
            web_url,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=15
        )
        html = web_resp.text

        # Try extracting directly from initial HTML JSON
        total_match = re.search(r'"(?:num_results|total_results)"\s*:\s*(\d+)', html)
        if total_match:
            total_results = int(total_match.group(1))

        seen_ids = set()
        for m in re.finditer(r'"id"\s*:\s*(\d+)', html):
            aid = m.group(1)
            if aid in seen_ids or len(aid) < 6:
                continue
            block = html[m.start():m.start() + 2200]
            title_m = re.search(r'"title"\s*:\s*"([^"]+)"', block)
            if not title_m:
                continue
            seen_ids.add(aid)

            dl_m = re.search(r'"nb_downloads"\s*:\s*(\d+)', block)
            view_m = re.search(r'"nb_views"\s*:\s*(\d+)', block)
            thumb_m = re.search(r'"thumbnail_url"\s*:\s*"([^"]+)"', block)
            kw_m = re.search(r'"keywords"\s*:\s*\[(.*?)\]', block)

            keywords = re.findall(r'"([^"]+)"', kw_m.group(1))[:35] if kw_m else []

            assets.append({
                "id": aid,
                "title": title_m.group(1).replace('\\"', '"'),
                "downloads": int(dl_m.group(1)) if dl_m else 0,
                "views": int(view_m.group(1)) if view_m else 0,
                "thumbnail": thumb_m.group(1).replace("\\u002F", "/").replace("\\/", "/") if thumb_m else "",
                "keywords": keywords
            })

        # Step 2: If HTML didn't yield items, call Ajax/Search with the acquired cookies
        if len(assets) == 0:
            ajax_resp = session.get(
                ajax_url,
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": web_url
                },
                timeout=15
            )
            if ajax_resp.status_code == 200 and ajax_resp.text.strip().startswith("{"):
                parsed = ajax_resp.json()
                total_results = int(parsed.get("num_results", parsed.get("total_results", 0)) or 0)
                items_dict = parsed.get("items", {})
                iterator = items_dict.values() if isinstance(items_dict, dict) else (items_dict if isinstance(items_dict, list) else [])

                for item in iterator:
                    if not isinstance(item, dict):
                        continue
                    aid = str(item.get("id", ""))
                    if not aid:
                        continue
                    kw_raw = item.get("keywords", [])
                    keywords = [k.strip() for k in kw_raw.split(",") if k.strip()][:35] if isinstance(kw_raw, str) else ([str(k) for k in kw_raw][:35] if isinstance(kw_raw, list) else [])

                    assets.append({
                        "id": aid,
                        "title": item.get("title", "Untitled"),
                        "downloads": int(item.get("nb_downloads", 0) or 0),
                        "views": int(item.get("nb_views", 0) or 0),
                        "thumbnail": item.get("thumbnail_url", ""),
                        "keywords": keywords
                    })

    result_payload = {
        "source": "Chrome TLS Adobe Analytics",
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
