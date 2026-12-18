"""Append one row per run to logs/runs.csv.

A flat CSV is enough for an MVP: it opens in Excel, and a dashboard can be built on
it later without a database.
"""

import csv
import os
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIELDS = ["timestamp", "source", "mode", "tools_called", "tool_call_count", "duration_ms", "errors"]


def _log_path() -> Path:
    # Overridable so tests don't write into the real logs folder.
    return Path(os.environ.get("LOGS_DIR", ROOT / "logs")) / "runs.csv"


def summarise_tools(tools_called: list[str]) -> str:
    # "check_campaign(20)" reads better in a spreadsheet than 20 repeated names.
    return "; ".join(f"{name}({n})" for name, n in Counter(tools_called).items())


def log_run(source: str, mode: str, tools_called: list[str], duration_ms: int, errors: list[str]) -> None:
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if is_new:
            writer.writeheader()
        writer.writerow({
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "mode": mode,
            "tools_called": summarise_tools(tools_called),
            "tool_call_count": len(tools_called),
            "duration_ms": duration_ms,
            "errors": " | ".join(errors),
        })
