"""Tests the Gemini tool-calling loop with a scripted fake model (no network, no key).

This checks OUR loop logic (executing tool calls, feeding results back, guardrails,
fallback). It does not test how well the real Gemini model plans.
"""

import pytest
from google import genai
from google.genai import types

from app.agent import run_agent


def _call_response(*calls):
    parts = [types.Part(function_call=types.FunctionCall(name=n, args=a)) for n, a in calls]
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts))])


def _text_response(text):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]))])


def _install_fake_client(monkeypatch, script):
    seen_contents = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            seen_contents.append(list(contents))
            step = script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

    class FakeClient:
        def __init__(self, api_key):
            self.models = FakeModels()

    monkeypatch.setattr(genai, "Client", FakeClient)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    return seen_contents


def test_loop_executes_tool_calls_and_feeds_results_back(monkeypatch):
    seen = _install_fake_client(monkeypatch, [
        _call_response(("find_declining_merchants", {"threshold_pct": 20})),
        _call_response(("check_campaign", {"campaign_id": "C013"}), ("draft_followup", {"merchant_id": "M004"})),
        _text_response("# Report\n\nDrafts are PENDING HUMAN APPROVAL."),
    ])
    result = run_agent(source="test")

    assert result.mode == "llm"
    assert result.tools_called == ["find_declining_merchants", "check_campaign", "draft_followup"]
    assert result.data["campaign_issues"][0]["campaign_id"] == "C013"
    # Third request must contain: user msg, model call, tool result, model calls, tool results.
    last_request = seen[-1]
    assert len(last_request) == 5
    assert last_request[-1].parts[0].function_response.name == "check_campaign"


def test_guardrail_appends_approval_section_if_model_omits_it(monkeypatch):
    _install_fake_client(monkeypatch, [
        _call_response(("draft_followup", {"merchant_id": "M004"})),
        _text_response("# Report\n\nHere is a message for M004."),  # no approval marker
    ])
    result = run_agent(source="test")
    assert "PENDING HUMAN APPROVAL" in result.markdown


def test_bad_tool_args_from_model_are_returned_as_errors_not_crashes(monkeypatch):
    _install_fake_client(monkeypatch, [
        _call_response(("check_campaign", {"campaign_id": "C999"})),
        _text_response("done"),
    ])
    result = run_agent(source="test")
    assert result.mode == "llm"
    assert any("C999" in e for e in result.errors)


@pytest.mark.parametrize("failure", [RuntimeError("quota exceeded"), ConnectionError("offline")])
def test_llm_failure_falls_back_to_template_report(monkeypatch, failure):
    _install_fake_client(monkeypatch, [failure])
    result = run_agent(source="test")
    assert result.mode == "no-llm (fallback)"
    assert "PENDING HUMAN APPROVAL" in result.markdown
    assert "LLM failed" in result.errors[0]
