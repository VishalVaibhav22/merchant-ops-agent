"""FastAPI service used by both n8n workflows.

- /report, /campaigns/{id}/check : the scheduled daily-report agent (CSV data)
- /tools/*                       : mock backend for the ops chat assistant (Postgres)

Run locally:  uvicorn app.main:app --reload
Docs:         http://127.0.0.1:8000/docs
"""

import os
import time

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

load_dotenv()  # before importing the agent, so GEMINI_* settings from .env are visible

from app import tools  # noqa: E402
from app.agent import DEFAULT_REQUEST, run_agent  # noqa: E402
from app.ops.api import router as ops_router  # noqa: E402
from app.run_log import log_run  # noqa: E402

app = FastAPI(title="Merchant Ops Agent", version="0.2.0")
app.include_router(ops_router)


class ReportRequest(BaseModel):
    request: str = DEFAULT_REQUEST
    force_no_llm: bool = False


@app.get("/health")
def health() -> dict:
    data_ready = (tools._data_dir() / "orders.csv").exists()
    return {
        "status": "ok",
        "data_ready": data_ready,
        "llm_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
    }


# Plain `def` (not async): FastAPI runs it in a thread pool, so the blocking
# Gemini HTTP calls don't freeze the server.
@app.post("/report")
def report(body: ReportRequest | None = None) -> dict:
    body = body or ReportRequest()
    try:
        result = run_agent(body.request, force_no_llm=body.force_no_llm, source="api")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return result.to_dict()


@app.get("/campaigns/{campaign_id}/check")
def campaign_check(campaign_id: str) -> dict:
    started = time.perf_counter()
    result = tools.check_campaign(campaign_id)
    errors = [result["error"]] if "error" in result else []
    log_run("api", "campaign_check", ["check_campaign"],
            round((time.perf_counter() - started) * 1000), errors)
    if errors:
        raise HTTPException(status_code=404, detail=result["error"])
    return result
