"""Static checks on the n8n workflow JSON (no n8n needed)."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHAT = json.loads((ROOT / "workflows" / "ops_assistant_chat.json").read_text(encoding="utf-8"))
WRITE_TOOLS = {"initiate_refund", "toggle_item_availability", "create_support_ticket"}


def test_committed_workflows_match_builder_and_prompt_file():
    # Fails if someone edits the prompt file or builder without regenerating the JSON.
    result = subprocess.run([sys.executable, "scripts/build_workflows.py", "--check"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_system_prompt_comes_from_prompt_file():
    agent = next(n for n in CHAT["nodes"] if n["name"] == "AI Agent")
    prompt = (ROOT / "prompts" / "ops_assistant_system_prompt.md").read_text(encoding="utf-8").strip()
    assert agent["parameters"]["options"]["systemMessage"] == "=" + prompt


def test_every_tool_node_is_wired_to_the_agent():
    tools = [n["name"] for n in CHAT["nodes"] if n["type"] == "n8n-nodes-base.httpRequestTool"]
    assert len(tools) == 8
    for name in tools:
        assert CHAT["connections"][name]["ai_tool"][0][0]["node"] == "AI Agent"


def _fields(node):
    p = node["parameters"]
    container = p.get("bodyParameters") or p.get("queryParameters")
    return {f["name"]: f["value"] for f in container["parameters"]}


def test_write_tools_take_user_message_from_trigger_not_from_model():
    # The confirmation guard is only trustworthy if the model cannot fill user_message.
    for node in CHAT["nodes"]:
        if node["name"] in WRITE_TOOLS:
            msg = _fields(node)["user_message"]
            assert "When chat message received" in msg and "$fromAI" not in msg


def test_session_and_turn_ids_are_sent_by_every_tool():
    for node in CHAT["nodes"]:
        if node["type"] == "n8n-nodes-base.httpRequestTool":
            fields = _fields(node)
            assert "sessionId" in fields["session_id"] and "$execution.id" in fields["turn_id"]
