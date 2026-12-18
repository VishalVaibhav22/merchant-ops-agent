"""Run the agent once and save the report to reports/report_YYYY-MM-DD.md.

Usage:
    python run_report.py              # uses Gemini if GEMINI_API_KEY is set
    python run_report.py --no-llm     # always use the deterministic template mode
"""

import argparse
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the merchant ops agent once.")
    parser.add_argument("--request", default=None, help="Request sent to the agent.")
    parser.add_argument("--no-llm", action="store_true", help="Skip Gemini even if a key is set.")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    from app.agent import DEFAULT_REQUEST, run_agent  # after load_dotenv so it sees the key

    result = run_agent(args.request or DEFAULT_REQUEST, force_no_llm=args.no_llm, source="cli")

    out_dir = ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"report_{date.today().isoformat()}.md"
    out_path.write_text(result.markdown, encoding="utf-8")

    print(result.markdown)
    print("-" * 60)
    print(f"mode={result.mode}  tools_called={len(result.tools_called)}  duration_ms={result.duration_ms}")
    if result.errors:
        print("errors:", *result.errors, sep="\n  ")
    print(f"saved: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
