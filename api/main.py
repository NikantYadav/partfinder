import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from api.pipeline import lookup_part

app = FastAPI(title="PartFinder")


class LookupReq(BaseModel):
    part: str
    brand: str | None = None
    stock_qty: str | None = None


@app.post("/api/lookup")
def lookup(req: LookupReq):
    try:
        return lookup_part(req.part, req.brand, req.stock_qty)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).parent / "static" / "index.html").read_text()
