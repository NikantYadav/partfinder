import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from logger import setup_logging, get_module_logger
from api.pipeline import lookup_part

setup_logging("partfinder", level="INFO")
logger = get_module_logger("api_main")

app = FastAPI(title="PartFinder")


class LookupReq(BaseModel):
    part: str
    brand: str | None = None
    stock_qty: str | None = None


@app.post("/api/lookup")
def lookup(req: LookupReq):
    logger.info(f"Looking up part: {req.part} (brand: {req.brand})")
    try:
        result = lookup_part(req.part, req.brand, req.stock_qty)
        stage = result.get("stage")
        if stage in ("unlocated", "located_only"):
            logger.warning(f"Lookup failed for part: {req.part} (stage: {stage}, reason: {result.get('reason') or result.get('error')})")
        else:
            logger.info(f"Successfully looked up part: {req.part} (stage: {stage})")
        return result
    except Exception as e:
        logger.error(f"Error looking up part {req.part}: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).parent / "static" / "index.html").read_text()
