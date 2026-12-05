import io
import os
import asyncio
import subprocess
import tempfile
import base64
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

@app.get("/")
def home():
    return {"status": "EPS Converter API is running!"}

def process_eps_sync(content: bytes) -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        eps_path = os.path.join(tmpdir, "input.eps")
        png_path = os.path.join(tmpdir, "output.png")

        with open(eps_path, "wb") as f:
            f.write(content)

        # Super fast rendering flags (-r36 and AlphaBits=1)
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
