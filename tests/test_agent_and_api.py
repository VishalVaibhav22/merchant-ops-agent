"""No-LLM mode and API smoke tests. No API key or network needed."""

import csv
import os
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent import run_agent
from app.main import app
from data.generate_data import DECLINING_MERCHANT_IDS

client = TestClient(app)


def test_no_llm_report_has_all_sections_and_never_claims_sending():
    result = run_agent(source="test")
    assert result.mode == "no-llm"
    assert result.errors == []
    md = result.markdown
    assert "## Declining merchants" in md
    assert "## Campaign QC issues" in md
    assert "PENDING HUMAN APPROVAL" in md
    assert len(result.data["followups"]) == len(DECLINING_MERCHANT_IDS)
    assert result.data["campaigns_checked"] == 20


def test_run_is_logged_to_csv():
    run_agent(source="test")
    log_file = Path(os.environ["LOGS_DIR"]) / "runs.csv"
    rows = list(csv.DictReader(log_file.open(encoding="utf-8")))
    assert rows[-1]["mode"] == "no-llm"
    assert "check_campaign(20)" in rows[-1]["tools_called"]


def test_health():
    assert client.get("/health").json()["status"] == "ok"


def test_report_endpoint_returns_markdown_and_json():
    body = client.post("/report", json={}).json()
    assert body["mode"] == "no-llm"
    assert "PENDING HUMAN APPROVAL" in body["markdown"]
    assert body["data"]["declining_merchants"]


def test_campaign_check_endpoint():
    assert client.get("/campaigns/C014/check").json()["violations"][0]["code"] == "DISCOUNT_OVER_90"
    assert client.get("/campaigns/C999/check").status_code == 404
