import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lsq_auth import _dpapi_protect, _dpapi_unprotect
from lead_ranker import LeadRanker, DailyShiftStats


def test_dpapi_roundtrip():
    secret = "test-lsq-secret-key-12345"
    enc = _dpapi_protect(secret)
    assert enc != secret
    assert _dpapi_unprotect(enc) == secret


def test_hard_exclusions():
    assert LeadRanker.is_hard_excluded({"ProspectStage": "Open - Demo Done", "mx_Custom_4": "", "mx_Custom_12": ""})
    assert LeadRanker.is_hard_excluded({"ProspectStage": "Open", "mx_Custom_4": "Deferred Hot", "mx_Custom_12": ""})
    assert LeadRanker.is_hard_excluded({"ProspectStage": "Open", "mx_Custom_4": "Wave Form not filled", "mx_Custom_12": ""})
    assert LeadRanker.is_hard_excluded({"ProspectStage": "Open", "mx_Custom_4": "Language Barrier", "mx_Custom_12": ""})
    assert LeadRanker.is_hard_excluded({"ProspectStage": "Won", "mx_Custom_4": "", "mx_Custom_12": ""})
    assert not LeadRanker.is_hard_excluded({"ProspectStage": "Non Contact", "mx_Custom_4": "Call Back", "mx_Custom_12": ""})


def test_4m_talktime_scoring_priority():
    ranker = LeadRanker(client=None)
    hi_lead = {
        "CreatedOn": "2026-12-04 08:00:00",
        "mx_Channel_Source": "WEBSITE",
        "mx_Stream": "JEE",
        "mx_City": "Bengaluru",
        "mx_Grade": "11",
    }
    hi_acts = [
        {"ActivityName": "Book a Demo", "ActivityDate": "2026-12-04 08:05:00"},
    ]
    lo_lead = {
        "CreatedOn": "2026-11-01 08:00:00",
        "mx_Channel_Source": "OTHER",
        "mx_Stream": "",
        "mx_City": "",
        "mx_Grade": "",
    }
    lo_acts = [
        {"ActivityName": "Outbound Call", "ActivityNote": "Status{=}NotAnswered", "ActivityDate": "2026-12-01 08:00:00"},
        {"ActivityName": "Outbound Call", "ActivityNote": "Status{=}NotAnswered", "ActivityDate": "2026-12-02 08:00:00"},
        {"ActivityName": "Outbound Call", "ActivityNote": "Status{=}NotAnswered", "ActivityDate": "2026-12-03 08:00:00"},
    ]

    hi_feat = ranker.extract_features(hi_lead, hi_acts)
    lo_feat = ranker.extract_features(lo_lead, lo_acts)

    hi_score, _, hi_p4, _ = ranker.score_features(hi_feat, "TALK_4M")
    lo_score, _, lo_p4, _ = ranker.score_features(lo_feat, "TALK_4M")
    assert hi_p4 > lo_p4
    assert hi_score > lo_score


def test_adaptive_kpi_pacer():
    stats = DailyShiftStats()
    stats.shift_start_ts = stats.shift_start_ts - (3 * 3600)  # 3 hours into shift
    stats.talktime_sec = 300  # only 5 mins talktime -> far behind pace!
    stats.dials = 40
    assert stats.resolve_effective_mode("AUTO_ADAPTIVE") == "DIALS_250"

    stats.talktime_sec = 5000  # on pace
    assert stats.resolve_effective_mode("AUTO_ADAPTIVE") == "TALK_4M"


def test_2hr_phone_cooldown():
    ranker = LeadRanker(client=None)
    test_num = "+91 9998887776"
    ranker.mark_phone_dialed(test_num)
    rem = ranker.is_phone_in_cooldown("09998887776")
    assert rem > 100  # ~120 mins remaining

    # Clean up test entry
    norm = ranker.normalize_phone(test_num)
    ranker.recent_phones.pop(norm, None)
    ranker._save_recent_calls()


if __name__ == "__main__":
    test_dpapi_roundtrip()
    test_hard_exclusions()
    test_4m_talktime_scoring_priority()
    test_adaptive_kpi_pacer()
    test_2hr_phone_cooldown()
    print("[OK] All LeadRanker + Auth + Adaptive KPI tests passed!")
