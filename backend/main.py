from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import os

from backend.analyzer import analyze, generate_insights

app = FastAPI(title="Perf Trace Analyzer")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend", "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
async def root():
    index = os.path.join(os.path.dirname(__file__), "..", "frontend", "index.html")
    with open(index) as f:
        return f.read()


@app.post("/analyze")
async def analyze_trace(file: UploadFile = File(...)):
    if not file.filename.endswith(".json"):
        raise HTTPException(400, "Only .json trace files are supported")
    raw = await file.read()
    if len(raw) > 200 * 1024 * 1024:
        raise HTTPException(413, "File too large (max 200MB)")
    try:
        data = analyze(raw)
        data["insights"] = generate_insights(data)
        data["filename"] = file.filename
        return JSONResponse(data)
    except Exception as e:
        raise HTTPException(500, f"Parse error: {e}")
