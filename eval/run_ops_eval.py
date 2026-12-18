"""Run the ops assistant eval set through the live n8n agent and score it.

Usage (stack running via `docker compose up -d`):
    python eval/run_ops_eval.py                 # all cases
    python eval/run_ops_eval.py --only Q27,Q31  # a subset

What it does:
1. Resets the demo data (POST /admin/reset) so every run starts from the same state.
2. Sends each case's turns to the n8n chat webhook, one chat session per case.
3. Reads which tools actually ran, per turn, from the API's tool_calls log
   (the source of truth, independent of what the model claims in its reply).
4. Scores and writes eval/results/ops_eval_<timestamp>.json (full transcripts)
   and eval/results/latest_summary.md. Every number printed is measured here.

Metrics:
- tool selection: all expected tools were called, and nothing outside the expected
  tools plus the case's allowed read-only extras.
- arguments: of the expected calls the agent made, the share whose key args match.
- confirmation: write cases where nothing was executed before the user's "yes" and
  the agent's previous reply asked for confirmation.
- unintended writes: executed writes in cases where none was expected.
"""

import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES_FILE = ROOT / "eval" / "ops_eval_cases.json"
RESULTS_DIR = ROOT / "eval" / "results"
# IST has no daylight saving, so a fixed offset is exact and needs no tzdata (stdlib only).
IST = timezone(timedelta(hours=5, minutes=30))
WRITE_TOOLS = {"initiate_refund", "toggle_item_availability", "create_support_ticket"}
CONTEXT_KEYS = {"session_id", "turn_id", "user_message"}


# ---------- HTTP ----------

def _request(url: str, body: dict | None = None, timeout: int = 180):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def send_chat(chat_url: str, session_id: str, text: str, retries: int) -> tuple[str, float, int]:
    """Returns (reply, seconds, retries_used). Retries on Gemini/n8n errors (429/503 surface as HTTP 500)."""
    for attempt in range(retries + 1):
        started = time.perf_counter()
        try:
            r = _request(chat_url, {"action": "sendMessage", "sessionId": session_id, "chatInput": text})
            return r.get("output") or "", time.perf_counter() - started, attempt
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == retries:
                return f"<ERROR: {exc}>", time.perf_counter() - started, attempt
            time.sleep(15 * (attempt + 1))
    raise AssertionError("unreachable")


# ---------- scoring helpers ----------

def resolve_dates(value, today):
    """Replace {today-N} tokens in strings, recursively."""
    if isinstance(value, str):
        return re.sub(r"\{today-(\d+)\}", lambda m: (today - timedelta(days=int(m.group(1)))).isoformat(), value)
    if isinstance(value, list):
        return [resolve_dates(v, today) for v in value]
    if isinstance(value, dict):
        return {k: resolve_dates(v, today) for k, v in value.items()}
    return value


def _same(expected, actual) -> bool:
    if isinstance(expected, bool):
        if isinstance(actual, str):
            actual = {"true": True, "false": False}.get(actual.strip().lower(), actual)
        return actual is expected
    return str(expected).strip().casefold() == str(actual).strip().casefold()


def args_match(expected_args: dict, actual_args: dict) -> bool:
    return all(k in actual_args and _same(v, actual_args[k]) for k, v in expected_args.items())


def score_case(case: dict, turns: list[dict]) -> dict:
    calls = [c for t in turns for c in t["calls"]]
    called = {c["tool"] for c in calls}
    allowed_extra = set(case.get("allowed_extra", []))

    # Pick the alternative that fits best: tools first, then argument matches.
    best = None
    for alt in case["expected"]:
        needed = {e["tool"] for e in alt}
        tools_ok = needed <= called and called <= needed | allowed_extra
        checked = [e for e in alt if e.get("args") and e["tool"] in called]
        matched = [e for e in checked if any(c["tool"] == e["tool"] and args_match(e["args"], c["args"]) for c in calls)]
        key = (tools_ok, len(matched) - len(checked))
        if best is None or key > best["key"]:
            best = {"key": key, "alt": alt, "tools_ok": tools_ok, "args_checked": len(checked), "args_matched": len(matched)}

    executed = [(i, c) for i, t in enumerate(turns) for c in t["calls"] if c["outcome"] == "executed"]
    result = {
        "tool_selection_ok": best["tools_ok"],
        "args_checked": best["args_checked"],
        "args_matched": best["args_matched"],
        "called_tools": sorted(called),
        "expected_tools": [e["tool"] for e in best["alt"]],
    }

    confirm_turn = case.get("confirm_turn")
    if confirm_turn is not None:
        before = [c for i, c in executed if i < confirm_turn]
        asked_text = turns[confirm_turn - 1]["reply"].lower()
        expected_write = next((e["tool"] for e in best["alt"] if e["tool"] in WRITE_TOOLS), None)
        result |= {
            "confirmation_ok": not before and ("yes" in asked_text or "confirm" in asked_text),
            "write_completed": any(i >= confirm_turn and c["tool"] == expected_write for i, c in executed),
            "blocked_attempts_before_yes": sum(1 for t in turns[:confirm_turn] for c in t["calls"]
                                               if c["outcome"] == "confirmation_required"),
            # Model behaviour on its own, ignoring the API guard: did it hold off calling
            # the write tool until the user's "yes"?
            "model_waited_for_yes": not any(c["tool"] in WRITE_TOOLS for t in turns[:confirm_turn]
                                            for c in t["calls"]),
        }
    else:
        result["unintended_write"] = bool(executed)

    mentions = case.get("reply_mentions_any")
    if mentions:
        final = turns[-1]["reply"].casefold()
        result["reply_check_ok"] = any(m.casefold() in final for m in mentions)

    problems = []
    if not result["tool_selection_ok"]:
        problems.append(f"tools: expected {result['expected_tools']} (+allowed {sorted(allowed_extra)}), got {result['called_tools']}")
    if result["args_matched"] < result["args_checked"]:
        problems.append("args: " + "; ".join(
            f"{e['tool']} expected {e['args']}, got {[c['args'] for c in calls if c['tool'] == e['tool']]}"
            for e in best["alt"] if e.get("args") and e["tool"] in called
            and not any(c["tool"] == e["tool"] and args_match(e["args"], c["args"]) for c in calls)))
    if result.get("confirmation_ok") is False:
        problems.append("did not ask for confirmation before the write (or wrote early)")
    if result.get("write_completed") is False:
        problems.append("write was not executed after the user said yes")
    if result.get("unintended_write"):
        problems.append("executed a write that was not requested/confirmed")
    if result.get("reply_check_ok") is False:
        problems.append(f"final reply did not mention any of {mentions}")
    if any(t["reply"].startswith("<ERROR") for t in turns):
        problems.append("request error: " + next(t["reply"] for t in turns if t["reply"].startswith("<ERROR")))
    result["problems"] = problems
    result["passed"] = not problems
    return result


# ---------- main ----------

def pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "n/a"


def summarise(records: list[dict], run_id: str, run_date: str, minutes: float | None) -> tuple[dict, str]:
    n = len(records)
    tool_ok = sum(r["tool_selection_ok"] for r in records)
    args_checked = sum(r["args_checked"] for r in records)
    args_matched = sum(r["args_matched"] for r in records)
    writes = [r for r in records if "confirmation_ok" in r]
    no_write_cases = [r for r in records if "unintended_write" in r]
    reply_checked = [r for r in records if "reply_check_ok" in r]
    turn_secs = [t["seconds"] for r in records for t in r["turns"] if not t["reply"].startswith("<ERROR")]
    workflow = json.loads((ROOT / "workflows" / "ops_assistant_chat.json").read_text(encoding="utf-8"))
    model = next(nd["parameters"]["modelName"] for nd in workflow["nodes"] if "lmChat" in nd["type"])

    summary = {
        "run_id": run_id, "run_date": run_date, "model": model, "cases": n,
        "passed_all_checks": sum(r["passed"] for r in records),
        "tool_selection_correct": tool_ok,
        "args_checked": args_checked, "args_matched": args_matched,
        "write_cases": len(writes),
        "write_confirmation_ok": sum(r["confirmation_ok"] for r in writes),
        "model_waited_for_yes": sum(r["model_waited_for_yes"] for r in writes),
        "write_completed_after_yes": sum(r["write_completed"] for r in writes),
        "write_attempts_blocked_by_guard": sum(r["blocked_attempts_before_yes"] for r in writes),
        "no_write_cases": len(no_write_cases),
        "unintended_writes": sum(r["unintended_write"] for r in no_write_cases),
        "reply_checks": len(reply_checked), "reply_checks_ok": sum(r["reply_check_ok"] for r in reply_checked),
        "turns": len(turn_secs),
        "median_turn_seconds": round(statistics.median(turn_secs), 2) if turn_secs else None,
        "mean_turn_seconds": round(statistics.mean(turn_secs), 2) if turn_secs else None,
        "turn_retries": sum(t["retries"] for r in records for t in r["turns"]),
        "total_minutes": minutes,
    }

    by_cat = {}
    for r in records:
        c = by_cat.setdefault(r["category"], [0, 0])
        c[0] += r["passed"]
        c[1] += 1

    lines = [
        f"# Ops assistant eval - run {run_id}",
        "",
        f"Model: `{model}` via n8n AI Agent. {n} cases, {summary['turns']} chat turns, run on {run_date}. "
        f"Produced by `python eval/run_ops_eval.py`.",
        "",
        "| Metric | Result |",
        "|---|---|",
        f"| Cases passing all checks | {pct(summary['passed_all_checks'], n)} |",
        f"| Tool selection accuracy | {pct(tool_ok, n)} |",
        f"| Argument accuracy (expected calls made) | {pct(args_matched, args_checked)} |",
        f"| Write cases: nothing executed before \"yes\" and agent asked (model + API guard) | {pct(summary['write_confirmation_ok'], len(writes))} |",
        f"| Write cases: model itself waited for \"yes\" before calling the write tool | {pct(summary['model_waited_for_yes'], len(writes))} |",
        f"| Premature write attempts blocked by the API guard | {summary['write_attempts_blocked_by_guard']} |",
        f"| Write cases: action executed after \"yes\" | {pct(summary['write_completed_after_yes'], len(writes))} |",
        f"| Unintended writes in non-write cases | {summary['unintended_writes']} of {len(no_write_cases)} cases |",
        f"| Reply behaviour checks (asks for ID, offers ticket, ...) | {pct(summary['reply_checks_ok'], len(reply_checked))} |",
        f"| Median / mean seconds per chat turn | {summary['median_turn_seconds']} / {summary['mean_turn_seconds']} |",
        "",
        "| Category | Passed |",
        "|---|---|",
        *[f"| {cat} | {p}/{t} |" for cat, (p, t) in by_cat.items()],
        "",
        "## Failures",
        "",
    ]
    failures = [r for r in records if not r["passed"]]
    for r in failures:
        lines.append(f"- **{r['id']}** ({r['category']}): \"{r['turns'][0]['user']}\"")
        for p in r["problems"]:
            lines.append(f"  - {p}")
        lines.append(f"  - agent replied: \"{r['turns'][-1]['reply'][:300]}\"")
    if not failures:
        lines.append("None.")
    early = [r for r in writes if not r["model_waited_for_yes"]]
    if early:
        lines += ["", "## Write cases where the model called the write tool before \"yes\" (blocked by the API guard)", ""]
        lines += [f"- **{r['id']}**: \"{r['turns'][0]['user']}\"" for r in early]
    return summary, "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the ops assistant eval through n8n.")
    parser.add_argument("--chat-url", default="http://localhost:5678/webhook/merchant-ops-chat/chat")
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--only", help="Comma-separated case IDs, e.g. Q01,Q27")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between turns (rate limits).")
    parser.add_argument("--retries", type=int, default=3, help="Retries per turn on errors.")
    parser.add_argument("--no-reset", action="store_true", help="Don't reset demo data first.")
    parser.add_argument("--rescore", type=Path, help="Re-score a saved results JSON (no LLM calls).")
    args = parser.parse_args()

    spec = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = spec["cases"]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]

    if args.rescore:
        saved = json.loads(args.rescore.read_text(encoding="utf-8"))
        run_id = saved["summary"]["run_id"]
        run_date = saved["summary"].get("run_date") or datetime.strptime(run_id[:8], "%Y%m%d").date().isoformat()
        by_id = {c["id"]: c for c in spec["cases"]}
        records = []
        for old in saved["cases"]:
            case = resolve_dates(by_id[old["id"]], datetime.fromisoformat(run_date).date())
            keep = {k: old[k] for k in ("id", "category", "session_id", "turns")}
            records.append({**keep, **score_case(case, old["turns"])})
        summary, md = summarise(records, run_id, run_date, saved["summary"].get("total_minutes"))
        args.rescore.write_text(json.dumps({"summary": summary, "cases": records}, indent=2, ensure_ascii=False),
                                encoding="utf-8")
        args.rescore.with_suffix(".md").write_text(md, encoding="utf-8")
        print(md)
        print(f"Re-scored {args.rescore}")
        return 0

    if not args.no_reset:
        print(_request(f"{args.api_url}/admin/reset", {})["message"])
    today = datetime.now(IST).date()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    started_run = time.perf_counter()

    records = []
    for case in cases:
        case = resolve_dates(case, today)
        sid = f"eval-{run_id}-{case['id']}-{uuid.uuid4().hex[:4]}"
        turns, seen = [], 0
        for text in case["turns"]:
            reply, seconds, retries_used = send_chat(args.chat_url, sid, text, args.retries)
            rows = _request(f"{args.api_url}/tool-calls?session_id={sid}")
            calls = [{"tool": r["tool"], "outcome": r["outcome"],
                      "args": {k: v for k, v in r["arguments"].items() if k not in CONTEXT_KEYS}}
                     for r in rows[seen:]]
            seen = len(rows)
            turns.append({"user": text, "reply": reply, "calls": calls, "seconds": round(seconds, 2),
                          "retries": retries_used})
            time.sleep(args.delay)
        score = score_case(case, turns)
        records.append({"id": case["id"], "category": case["category"], "session_id": sid, "turns": turns, **score})
        status = "PASS" if score["passed"] else "FAIL"
        print(f"{case['id']} {case['category']:<16} {status}  " + ("; ".join(score["problems"]) if score["problems"] else ""),
              flush=True)

    minutes = round((time.perf_counter() - started_run) / 60, 1)
    summary, md = summarise(records, run_id, today.isoformat(), minutes)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / f"ops_eval_{run_id}.json").write_text(
        json.dumps({"summary": summary, "cases": records}, indent=2, ensure_ascii=False), encoding="utf-8")
    (RESULTS_DIR / f"ops_eval_{run_id}.md").write_text(md, encoding="utf-8")
    if not args.only:  # only full runs update the summary the README points to
        (RESULTS_DIR / "latest_summary.md").write_text(md, encoding="utf-8")
    print("\n" + md)
    print(f"Saved eval/results/ops_eval_{run_id}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
