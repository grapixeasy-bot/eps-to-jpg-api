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
from playwright.async_api import async_playwright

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
    return {"status": "EPS Converter & Playwright Adobe Analytics API is running!"}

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

async def fetch_with_real_browser(target_url: str) -> str:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"]
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768},
            locale="en-US"
        )
        page = await context.new_page()

        # Block heavy fonts/media to make page load super fast
        await page.route("**/*", lambda route: route.abort() if route.request.resource_type in ["font", "media", "stylesheet"] else route.continue_())

        await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(2000)
        html = await page.content()
        await browser.close()
        return html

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

    params = {"search_page": page.strip()}

    if sort == "downloads":
        params["order"] = "nb_downloads"
    elif sort == "recent":
        params["order"] = "creation"
    else:
        params["order"] = "relevance"

    if type in ["vector", "photo", "illustration"]:
        params[f"filters[content_type:{type}]"] = "1"

    if ai == "exclude_ai":
        params["filters[generative_ai]"] = "0"
    elif ai == "only_ai":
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

    now = time.time()
    if target_url in ADOBE_TRACKER_CACHE:
        cached = ADOBE_TRACKER_CACHE[target_url]
        if now - cached["timestamp"] < CACHE_TTL:
            return cached["data"]

    try:
        async with render_semaphore:
            html = await fetch_with_real_browser(target_url)

        total_results = 0
        total_match = re.search(r'"(?:num_results|total_results)"\s*:\s*(\d+)', html)
        if total_match:
            total_results = int(total_match.group(1))

        assets = []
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

            keywords = []
            if kw_m:
                keywords = re.findall(r'"([^"]+)"', kw_m.group(1))[:35]

            assets.append({
                "id": aid,
                "title": title_m.group(1).replace('\\"', '"'),
                "downloads": int(dl_m.group(1)) if dl_m else 0,
                "views": int(view_m.group(1)) if view_m else 0,
                "thumbnail": thumb_m.group(1).replace("\\u002F", "/").replace("\\/", "/") if thumb_m else "",
                "keywords": keywords
            })

        result_payload = {
            "source": "Real Browser Adobe Analytics",
            "totalResults": total_results,
            "page": int(page) if page.isdigit() else 1,
            "assets": assets[:50]
        }

        if len(assets) > 0:
            ADOBE_TRACKER_CACHE[target_url] = {
                "timestamp": now,
                "data": result_payload
            }

        return result_payload

    except Exception as e:
        return {"source": "error", "totalResults": 0, "assets": [], "error": str(e)}
