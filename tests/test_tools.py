import pytest

from app.tools import check_campaign, draft_followup, find_declining_merchants, get_sales_summary
from data.generate_data import DECLINING_MERCHANT_IDS, EXPECTED_CAMPAIGN_VIOLATIONS


# ---------- find_declining_merchants ----------

def test_finds_exactly_the_planted_declining_merchants():
    found = {m["merchant_id"] for m in find_declining_merchants(20)}
    assert found == set(DECLINING_MERCHANT_IDS)


def test_declining_results_respect_threshold_and_are_sorted_worst_first():
    results = find_declining_merchants(20)
    changes = [m["orders_pct_change"] for m in results]
    assert all(c <= -20 for c in changes)
    assert changes == sorted(changes)


def test_higher_threshold_returns_a_subset():
    loose = {m["merchant_id"] for m in find_declining_merchants(20)}
    strict = {m["merchant_id"] for m in find_declining_merchants(45)}
    assert strict <= loose


def test_impossible_threshold_returns_empty_list():
    assert find_declining_merchants(101) == []


def test_sales_summary_matches_declining_numbers():
    s = get_sales_summary(DECLINING_MERCHANT_IDS[0], 7)
    assert s["current_orders"] < s["previous_orders"]
    assert get_sales_summary("M999", 7) == {"error": "unknown merchant_id 'M999'"}


# ---------- check_campaign ----------

@pytest.mark.parametrize("campaign_id,expected", sorted(EXPECTED_CAMPAIGN_VIOLATIONS.items()))
def test_check_campaign_matches_expected_labels(campaign_id, expected):
    result = check_campaign(campaign_id)
    assert sorted(v["code"] for v in result["violations"]) == expected
    assert result["passed"] == (not expected)


def test_check_campaign_unknown_id_returns_error_not_exception():
    assert "error" in check_campaign("C999")


def test_check_campaign_is_deterministic():
    assert check_campaign("C018") == check_campaign("C018")


# ---------- draft_followup ----------

def test_followup_is_marked_pending_approval_and_mentions_campaign_issue():
    # M004 is declining and owns C013, which is expired.
    draft = draft_followup("M004")
    assert draft["status"] == "PENDING HUMAN APPROVAL"
    assert "Summer Blast" in draft["message"]


def test_followup_does_not_claim_no_campaign_when_merchant_has_a_clean_one():
    # M001 owns C001, which passes QC.
    message = draft_followup("M001")["message"]
    assert "don't have a campaign" not in message
    assert "needs attention" not in message
