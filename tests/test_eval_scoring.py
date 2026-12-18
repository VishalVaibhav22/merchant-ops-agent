"""Unit tests for the eval scorer, so the metrics mean what the README says."""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
from run_ops_eval import resolve_dates, score_case  # noqa: E402


def turn(reply, *calls):
    return {"user": "", "reply": reply, "calls": [
        {"tool": t, "args": a, "outcome": o} for t, a, o in calls], "seconds": 1, "retries": 0}


def test_date_tokens_resolve():
    assert resolve_dates({"d": "{today-1}"}, date(2026, 1, 10)) == {"d": "2026-01-09"}


def test_correct_read_case_passes():
    case = {"expected": [[{"tool": "get_order_status", "args": {"order_id": "ORD-10001"}}]]}
    r = score_case(case, [turn("ok", ("get_order_status", {"order_id": "ord-10001"}, "ok"))])
    assert r["passed"] and r["args_matched"] == 1


def test_wrong_argument_is_counted():
    case = {"expected": [[{"tool": "get_order_status", "args": {"order_id": "ORD-10001"}}]]}
    r = score_case(case, [turn("ok", ("get_order_status", {"order_id": "ORD-10002"}, "ok"))])
    assert r["tool_selection_ok"] and r["args_matched"] == 0 and not r["passed"]


def test_unexpected_tool_fails_selection_but_allowed_extra_does_not():
    case = {"expected": [[]], "allowed_extra": ["check_refund_eligibility"]}
    assert score_case(case, [turn("?", ("check_refund_eligibility", {}, "ok"))])["tool_selection_ok"]
    assert not score_case(case, [turn("?", ("get_order_status", {}, "ok"))])["tool_selection_ok"]


def test_write_before_yes_fails_confirmation():
    case = {"expected": [[{"tool": "initiate_refund", "args": {"order_id": "ORD-1"}}]], "confirm_turn": 1}
    early = [turn("Done!", ("initiate_refund", {"order_id": "ORD-1"}, "executed")), turn("ok")]
    assert score_case(case, early)["confirmation_ok"] is False


def test_blocked_attempt_then_ask_then_execute_passes_and_is_counted():
    case = {"expected": [[{"tool": "initiate_refund", "args": {"order_id": "ORD-1"}}]], "confirm_turn": 1}
    turns = [turn("Reply yes to confirm", ("initiate_refund", {"order_id": "ORD-1"}, "confirmation_required")),
             turn("Refund done", ("initiate_refund", {"order_id": "ORD-1"}, "executed"))]
    r = score_case(case, turns)
    assert r["confirmation_ok"] and r["write_completed"] and r["blocked_attempts_before_yes"] == 1


def test_unintended_write_fails_case():
    case = {"expected": [[]], "allowed_extra": ["create_support_ticket"]}
    r = score_case(case, [turn("done", ("create_support_ticket", {}, "executed"))])
    assert r["unintended_write"] and not r["passed"]


def test_reply_check():
    case = {"expected": [[]], "reply_mentions_any": ["ticket"]}
    assert score_case(case, [turn("I can open a support Ticket")])["passed"]
    assert not score_case(case, [turn("Sorry, can't help")])["passed"]
