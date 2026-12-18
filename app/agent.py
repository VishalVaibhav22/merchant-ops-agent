"""Merchant ops agent: Gemini function calling, with a no-LLM fallback.

LLM mode:     Gemini reads the request, decides which tools to call, we execute them
              and send results back, until it writes the final markdown report.
No-LLM mode:  if GEMINI_API_KEY is missing (or the LLM call fails), the same tools
              run in a fixed order and a template renders the report. The project
              therefore always produces a report, with or without a key.

In both modes, follow-up messages are drafts only. Nothing here sends anything.
"""

import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime

from app import tools
from app.run_log import log_run

DEFAULT_REQUEST = "Prepare today's merchant ops report"
# gemini-2.5-flash was the original default; Google now returns 404 for it on new keys.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DECLINE_THRESHOLD_PCT = 20.0
MAX_TURNS = 10  # stops a confused model from looping forever (and burning quota)
APPROVAL_MARKER = "PENDING HUMAN APPROVAL"

TOOL_FUNCTIONS = [
    tools.find_declining_merchants,
    tools.get_sales_summary,
    tools.list_campaigns,
    tools.check_campaign,
    tools.draft_followup,
]
TOOLS_BY_NAME = {fn.__name__: fn for fn in TOOL_FUNCTIONS}

SYSTEM_PROMPT = """You are an operations assistant for a merchant success team.
Data is as of {as_of}. Produce a short daily ops report in markdown.

Steps:
1. Call find_declining_merchants with threshold_pct={threshold}.
2. Call list_campaigns, then check_campaign for EVERY campaign.
3. Call draft_followup for every declining merchant.

Report format (markdown):
# Merchant Ops Report - {as_of}
## Declining merchants  (table: merchant, city, last 7d orders, previous 7d, % change)
## Campaign QC issues   (table: campaign, merchant, issues; then "X of N campaigns passed")
## Follow-up drafts - {marker}
  (each draft in full, under its merchant name)

Rules:
- Use only numbers returned by tools. Never invent data.
- Follow-ups are drafts. Never say a message was sent. Label them "{marker}".
- Keep commentary to one or two sentences."""


@dataclass
class RunResult:
    mode: str
    markdown: str
    data: dict
    tools_called: list[str]
    errors: list[str]
    duration_ms: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ToolRunner:
    """Executes tool calls and keeps their results.

    Keeping results lets us return structured JSON and enforce the approval
    guardrail no matter how the LLM chose to word its report.
    """
    tools_called: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    declining: list[dict] = field(default_factory=list)
    campaign_checks: dict[str, dict] = field(default_factory=dict)
    followups: dict[str, dict] = field(default_factory=dict)

    def call(self, name: str, args: dict):
        self.tools_called.append(name)
        fn = TOOLS_BY_NAME.get(name)
        if fn is None:
            result = {"error": f"unknown tool {name!r}"}
        else:
            try:
                result = fn(**args)
            except Exception as exc:  # report to the model instead of crashing the run
                result = {"error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict) and "error" in result:
            self.errors.append(f"{name}({args}): {result['error']}")
            return result

        if name == "find_declining_merchants":
            self.declining = result
        elif name == "check_campaign":
            self.campaign_checks[result["campaign_id"]] = result
        elif name == "draft_followup":
            self.followups[result["merchant_id"]] = result
        return result

    def data(self, as_of: str) -> dict:
        checks = list(self.campaign_checks.values())
        return {
            "as_of": as_of,
            "declining_merchants": self.declining,
            "campaigns_checked": len(checks),
            "campaign_issues": [c for c in checks if c["violations"]],
            "followups": list(self.followups.values()),
        }


# ---------- no-LLM mode ----------

def _run_fixed_plan(runner: ToolRunner) -> None:
    # Same tools the LLM is asked to use, in a fixed order.
    declining = runner.call("find_declining_merchants", {"threshold_pct": DECLINE_THRESHOLD_PCT})
    for c in runner.call("list_campaigns", {}):
        runner.call("check_campaign", {"campaign_id": c["campaign_id"]})
    for m in declining:
        runner.call("draft_followup", {"merchant_id": m["merchant_id"]})


def _followups_markdown(followups: list[dict]) -> str:
    lines = [f"## Follow-up drafts - {APPROVAL_MARKER}", "",
             "> Nothing below has been sent. A person must review and approve each message."]
    if not followups:
        lines += ["", "_No follow-ups drafted._"]
    for f in followups:
        quoted = "\n".join(f"> {line}" if line else ">" for line in f["message"].splitlines())
        lines += ["", f"### {f['merchant_name']} ({f['merchant_id']}) - {f['status']}", "", quoted]
    return "\n".join(lines)


def render_template_report(data: dict, mode: str) -> str:
    lines = [
        f"# Merchant Ops Report - {data['as_of']}",
        "",
        f"_Mode: {mode} | Data as of {data['as_of']} | Generated {datetime.now():%Y-%m-%d %H:%M}_",
        "",
        f"## Declining merchants (orders down >= {DECLINE_THRESHOLD_PCT:g}%, last 7 days vs previous 7)",
        "",
    ]
    if data["declining_merchants"]:
        lines += ["| Merchant | City | Category | Last 7d orders | Previous 7d | Change |",
                  "|---|---|---|---:|---:|---:|"]
        for m in data["declining_merchants"]:
            lines.append(f"| {m['name']} ({m['merchant_id']}) | {m['city']} | {m['category']} | "
                         f"{m['current_orders']} | {m['previous_orders']} | {m['orders_pct_change']}% |")
    else:
        lines.append("_No merchants crossed the threshold._")

    issues = data["campaign_issues"]
    lines += ["", "## Campaign QC issues", ""]
    if issues:
        lines += ["| Campaign | Merchant | Issues |", "|---|---|---|"]
        for c in issues:
            found = "<br>".join(f"**{v['code']}**: {v['message']}" for v in c["violations"])
            lines.append(f"| {c['campaign_id']} {c['title']} | {c['merchant_id']} | {found} |")
    passed = data["campaigns_checked"] - len(issues)
    lines += ["", f"{passed} of {data['campaigns_checked']} campaigns passed all checks.", ""]
    lines.append(_followups_markdown(data["followups"]))
    return "\n".join(lines) + "\n"


# ---------- LLM mode ----------

def _run_gemini(request: str, api_key: str, runner: ToolRunner, as_of: str) -> str:
    # Imported lazily so no-LLM mode works even if the SDK isn't installed.
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT.format(as_of=as_of, threshold=DECLINE_THRESHOLD_PCT,
                                                marker=APPROVAL_MARKER),
        # The SDK turns these functions into tool schemas from their type hints and docstrings.
        tools=TOOL_FUNCTIONS,
        # We run the tool loop ourselves so every call is logged and guarded.
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.2,
    )
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    contents = [types.Content(role="user", parts=[types.Part.from_text(text=request)])]

    for _ in range(MAX_TURNS):
        response = client.models.generate_content(model=model, contents=contents, config=config)
        calls = response.function_calls
        if not calls:
            return response.text or ""
        contents.append(response.candidates[0].content)  # keep the model's tool requests in history
        parts = [
            types.Part.from_function_response(
                name=call.name, response={"result": runner.call(call.name, dict(call.args or {}))})
            for call in calls
        ]
        contents.append(types.Content(role="user", parts=parts))
    raise RuntimeError(f"agent did not finish within {MAX_TURNS} turns")


# ---------- entry point ----------

def run_agent(request: str = DEFAULT_REQUEST, force_no_llm: bool = False, source: str = "cli") -> RunResult:
    started = time.perf_counter()
    as_of = tools.data_as_of().isoformat()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    runner = ToolRunner()
    errors: list[str] = []

    if api_key and not force_no_llm:
        try:
            markdown = _run_gemini(request, api_key, runner, as_of)
            mode = "llm"
            data = runner.data(as_of)
            # Guardrail: drafts must always be visibly marked as unsent.
            if data["followups"] and APPROVAL_MARKER not in markdown:
                markdown = markdown.rstrip() + "\n\n" + _followups_markdown(data["followups"]) + "\n"
        except Exception as exc:
            errors.append(f"LLM failed, used no-LLM fallback: {type(exc).__name__}: {exc}")
            errors.extend(runner.errors)
            runner = ToolRunner()  # start clean so results aren't counted twice
            mode = "no-llm (fallback)"
    else:
        mode = "no-llm"

    if mode != "llm":
        _run_fixed_plan(runner)
        data = runner.data(as_of)
        markdown = render_template_report(data, mode)

    errors.extend(runner.errors)
    duration_ms = round((time.perf_counter() - started) * 1000)
    log_run(source, mode, runner.tools_called, duration_ms, errors)
    return RunResult(mode, markdown, data, runner.tools_called, errors, duration_ms)
