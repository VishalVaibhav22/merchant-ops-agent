"""Build the importable n8n workflow JSON files in /workflows.

Usage:  python scripts/build_workflows.py          (writes the files)
        python scripts/build_workflows.py --check  (exit 1 if they are out of date)

Why generate instead of exporting from the n8n UI by hand: the system prompt lives in
prompts/ops_assistant_system_prompt.md and must stay identical to what the agent
uses. This script copies it into the workflow, and a test fails if someone edits one
without the other. The output is normal n8n workflow JSON (import it in the UI or
with `n8n import:workflow`).
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / "workflows"
PROMPT_FILE = ROOT / "prompts" / "ops_assistant_system_prompt.md"

API = "http://api:8000"
CHAT_MODEL = "models/gemini-3.5-flash-lite"
CHAT_WEBHOOK_ID = "merchant-ops-chat"   # chat URL: /webhook/merchant-ops-chat/chat
GEMINI_CREDENTIAL = {"googlePalmApi": {"id": "gemini-from-env", "name": "Google Gemini (from .env)"}}
TRIGGER = "When chat message received"

# Filled from the chat trigger, never by the model, so the API can trust them.
SESSION = f"={{{{ $('{TRIGGER}').first().json.sessionId }}}}"
USER_MESSAGE = f"={{{{ $('{TRIGGER}').first().json.chatInput }}}}"
TURN = "={{ $execution.id }}"


def from_ai(name: str, description: str, kind: str = "string") -> str:
    # $fromAI() marks a value the model must supply; n8n adds it to the tool schema.
    return f"={{{{ $fromAI('{name}', `{description}`, '{kind}') }}}}"


def http_tool(name: str, description: str, method: str, path: str, params: dict, write: bool, x: int) -> dict:
    """One n8n HTTP Request Tool node = one tool the agent can call."""
    fixed = {"session_id": SESSION, "turn_id": TURN}
    if write:
        fixed["user_message"] = USER_MESSAGE
    fields = [{"name": k, "value": v} for k, v in {**params, **fixed}.items()]
    parameters = {"toolDescription": description, "method": method, "url": API + path}
    if method == "GET":
        parameters |= {"sendQuery": True, "queryParameters": {"parameters": fields}}
    else:
        parameters |= {"sendBody": True, "specifyBody": "keypair", "bodyParameters": {"parameters": fields}}
    parameters["options"] = {}
    return {
        "parameters": parameters,
        "id": f"tool-{name}",
        "name": name,
        "type": "n8n-nodes-base.httpRequestTool",
        "typeVersion": 4.2,
        "position": [x, 420],
    }


ORDER_ID = from_ai("order_id", "Order ID exactly as the user gave it, format ORD-10001. Never invent one.")
MERCHANT_ID = from_ai("merchant_id", "Merchant ID exactly as the user gave it, format MER-1001. Never invent one.")
DATE = from_ai("date", "Date in YYYY-MM-DD (convert words like yesterday using today's date).")

TOOLS = [
    ("get_order_status", "Get an order's status, amount, payment method, payment state and timestamps.",
     "GET", "/tools/order-status", {"order_id": ORDER_ID}, False),
    ("get_settlement_status", "Get a merchant's settlement (payout) for the orders of one business date: "
     "settled, pending or failed, with amounts, UTR and failure reason.",
     "GET", "/tools/settlement-status", {"merchant_id": MERCHANT_ID, "date": DATE}, False),
    ("check_refund_eligibility", "Check whether an order can be refunded and why not. Call before initiate_refund.",
     "GET", "/tools/refund-eligibility", {"order_id": ORDER_ID}, False),
    ("list_menu_items", "List a merchant's menu items with item_id, price and availability. "
     "Use it to find an item_id from an item name.",
     "GET", "/tools/menu-items", {"merchant_id": MERCHANT_ID}, False),
    ("merchant_daily_summary", "Get one merchant's totals for a date: orders, GMV, failed payments, refunds.",
     "GET", "/tools/merchant-daily-summary", {"merchant_id": MERCHANT_ID, "date": DATE}, False),
    ("initiate_refund", "WRITE ACTION. Refund the full amount of an order. Only call after the user replied "
     "yes to your confirmation question.",
     "POST", "/tools/refunds",
     {"order_id": ORDER_ID, "reason": from_ai("reason", "Short reason for the refund, from the user.")}, True),
    ("toggle_item_availability", "WRITE ACTION. Mark a menu item available or unavailable. Only call after the "
     "user replied yes to your confirmation question.",
     "POST", "/tools/menu-items/availability",
     {"merchant_id": MERCHANT_ID,
      "item_id": from_ai("item_id", "Menu item ID, format ITM-1011, from the user or list_menu_items."),
      "available": from_ai("available", "true to make the item available, false to make it unavailable.", "boolean")},
     True),
    ("create_support_ticket", "WRITE ACTION. Create a support ticket for a merchant. Only call after the user "
     "replied yes to your confirmation question.",
     "POST", "/tools/tickets",
     {"merchant_id": MERCHANT_ID,
      "category": from_ai("category", "One of: payments, settlements, orders, menu, technical, account, other."),
      "summary": from_ai("summary", "One or two sentences describing the issue."),
      "priority": from_ai("priority", "One of: low, medium, high, urgent.")},
     True),
]


def ops_assistant_workflow() -> dict:
    prompt = PROMPT_FILE.read_text(encoding="utf-8").strip()
    nodes = [
        {
            "parameters": {
                "public": True,
                "mode": "hostedChat",  # chat page + JSON endpoint at /webhook/<webhookId>/chat
                "initialMessages": "Hi! I'm the Merchant Ops Assistant. Ask me about orders, settlements, "
                                   "refunds, menu items or daily summaries.",
                "options": {"title": "Merchant Ops Assistant",
                            "subtitle": "Demo on synthetic data. Write actions ask for confirmation.",
                            # One JSON reply per message (not streaming), which the eval script needs.
                            "responseMode": "lastNode"},
            },
            "id": "chat-trigger",
            "name": TRIGGER,
            "type": "@n8n/n8n-nodes-langchain.chatTrigger",
            "typeVersion": 1.1,
            "position": [0, 0],
            "webhookId": CHAT_WEBHOOK_ID,
        },
        {
            "parameters": {
                "options": {
                    "systemMessage": "=" + prompt,  # "=" makes n8n evaluate the {{ $now }} expression
                    "maxIterations": 8,
                    "returnIntermediateSteps": True,  # lets the eval see tool calls in the response
                },
            },
            "id": "ai-agent",
            "name": "AI Agent",
            "type": "@n8n/n8n-nodes-langchain.agent",
            "typeVersion": 1.7,
            "position": [320, 0],
        },
        {
            "parameters": {"modelName": CHAT_MODEL, "options": {"temperature": 0.1}},
            "id": "gemini-model",
            "name": "Google Gemini Chat Model",
            "type": "@n8n/n8n-nodes-langchain.lmChatGoogleGemini",
            "typeVersion": 1,
            "position": [0, 420],
            "credentials": GEMINI_CREDENTIAL,
        },
        {
            # Per-session chat history, needed so "yes" refers to the action just proposed.
            "parameters": {"contextWindowLength": 12},
            "id": "chat-memory",
            "name": "Chat Memory",
            "type": "@n8n/n8n-nodes-langchain.memoryBufferWindow",
            "typeVersion": 1.3,
            "position": [160, 420],
        },
    ]
    connections = {
        TRIGGER: {"main": [[{"node": "AI Agent", "type": "main", "index": 0}]]},
        "Google Gemini Chat Model": {"ai_languageModel": [[{"node": "AI Agent", "type": "ai_languageModel", "index": 0}]]},
        "Chat Memory": {"ai_memory": [[{"node": "AI Agent", "type": "ai_memory", "index": 0}]]},
    }
    for i, spec in enumerate(TOOLS):
        node = http_tool(*spec, x=320 + 160 * i)
        nodes.append(node)
        connections[node["name"]] = {"ai_tool": [[{"node": "AI Agent", "type": "ai_tool", "index": 0}]]}
    return {
        "id": "merchantOpsChat01",
        "name": "Merchant Ops Assistant (chat)",
        "nodes": nodes,
        "connections": connections,
        "active": True,
        "settings": {"executionOrder": "v1"},
        "pinData": {},
    }


def daily_report_workflow() -> dict:
    return {
        "id": "merchantOpsDaily01",
        "name": "Merchant Ops Daily Report",
        "nodes": [
            {
                "parameters": {"rule": {"interval": [{"triggerAtHour": 9}]}},
                "id": "daily-trigger",
                "name": "Every day at 9am",
                "type": "n8n-nodes-base.scheduleTrigger",
                "typeVersion": 1.2,
                "position": [0, 0],
            },
            {
                # Lets you run the report on demand (editor button or `n8n execute`).
                "parameters": {},
                "id": "manual-trigger",
                "name": "Run now",
                "type": "n8n-nodes-base.manualTrigger",
                "typeVersion": 1,
                "position": [0, 200],
            },
            {
                "parameters": {
                    "method": "POST",
                    "url": f"{API}/report",
                    "sendBody": True,
                    "specifyBody": "json",
                    "jsonBody": "{\n  \"request\": \"Prepare today's merchant ops report\"\n}",
                    "options": {"timeout": 180000},
                },
                "id": "run-report",
                "name": "Run ops agent",
                "type": "n8n-nodes-base.httpRequest",
                "typeVersion": 4.2,
                "position": [240, 0],
            },
            {
                "parameters": {"assignments": {"assignments": [
                    {"id": "a-mode", "name": "mode", "value": "={{ $json.mode }}", "type": "string"},
                    {"id": "a-md", "name": "report_markdown", "value": "={{ $json.markdown }}", "type": "string"},
                    {"id": "a-fu", "name": "followups_pending_approval",
                     "value": "={{ $json.data.followups.length }}", "type": "number"},
                ]}, "options": {}},
                "id": "show-report",
                "name": "Show report",
                "type": "n8n-nodes-base.set",
                "typeVersion": 3.4,
                "position": [480, 0],
            },
        ],
        "connections": {
            "Every day at 9am": {"main": [[{"node": "Run ops agent", "type": "main", "index": 0}]]},
            "Run now": {"main": [[{"node": "Run ops agent", "type": "main", "index": 0}]]},
            "Run ops agent": {"main": [[{"node": "Show report", "type": "main", "index": 0}]]},
        },
        "active": True,
        "settings": {"executionOrder": "v1"},
        "pinData": {},
    }


BUILDERS = {"ops_assistant_chat.json": ops_assistant_workflow, "daily_report.json": daily_report_workflow}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="Fail if the committed JSON is out of date.")
    args = parser.parse_args()
    WORKFLOWS.mkdir(exist_ok=True)
    stale = []
    for filename, build in BUILDERS.items():
        text = json.dumps(build(), indent=2, ensure_ascii=False) + "\n"
        path = WORKFLOWS / filename
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(filename)
        else:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
    if stale:
        print("Out of date (run python scripts/build_workflows.py):", ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
