import io
import os
import subprocess
import tempfile
import base64
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image

app = FastAPI()

# Allow your website (csvstock.cc.cd) to call this API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def home():
    return {"status": "EPS Converter API is running!"}

@app.post("/convert-eps")
async def convert_eps(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".eps"):
        raise HTTPException(status_code=400, detail="Only .eps files are supported")

    try:
        content = await file.read()
        with tempfile.TemporaryDirectory() as tmpdir:
            eps_path = os.path.join(tmpdir, "input.eps")
            png_path = os.path.join(tmpdir, "output.png")

            with open(eps_path, "wb") as f:
                f.write(content)

            # Run native Ghostscript at 72 DPI with EPSCrop
            cmd = [
                "gs",
                "-dSAFER",
                "-dBATCH",
                "-dNOPAUSE",
                "-dEPSCrop",
                "-sDEVICE=png16m",
                "-r72",
                f"-sOutputFile={png_path}",
                eps_path
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # Open with Pillow, add white background, resize to max 600px, and export JPEG
            with Image.open(png_path) as img:
                img = img.convert("RGBA")
                bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
                combined = Image.alpha_composite(bg, img).convert("RGB")
                combined.thumbnail((600, 600))

                buf = io.BytesIO()
                combined.save(buf, format="JPEG", quality=85)
                b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")

            return {"preview": f"data:image/jpeg;base64,{b64_str}"}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
