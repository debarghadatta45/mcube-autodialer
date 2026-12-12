"""
LeadRankerPro Pure-Python Top-50 Scoring Engine & Adaptive KPI Pacer
====================================================================
Zero pandas/sklearn bloat: pure-Python multiplicative scoring
  Score = P(Pick Up Now | IST Hour, Streak) * P(Talk > 4m | Intent, Recency)
with:
  - Hard exclusions: Demo Done, Deferred Hot, Wave Form not filled, Language Barrier, etc.
  - Top-50 queue with 1-hour background delta refresh + recurring overflow
  - Adaptive KPI Pacer: Sales/4m+ Talktime (2.5h goal) <-> 250+ Dials catch-up
  - Online Bayesian/EMA outcome learning persisted in model_weights.json
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from lsq_auth import get_vault_dir
from lsq_client import LeadSquaredClient


IST_OFFSET = timezone(timedelta(hours=5, minutes=30))

QUEUE_CACHE_PATH = os.path.join(get_vault_dir(), "ranked_queue.json")
WEIGHTS_PATH = os.path.join(get_vault_dir(), "model_weights.json")
DAILY_STATS_PATH = os.path.join(get_vault_dir(), "daily_stats.json")
ACTIVITY_CACHE_PATH = os.path.join(get_vault_dir(), "activity_cache.json")
RECENT_CALLS_PATH = os.path.join(get_vault_dir(), "recent_calls.json")
PHONE_COOLDOWN_SECONDS = 7200  # 2-hour cooldown per 10-digit phone number
FEATURE_SCHEMA_VERSION = 9

CALL_DISP_EXCLUDE_KEYWORDS = (
    "invalid lead",
    "wrong_invalid",
    "greater than 13th",
    "course not available",
    "teacher enquiry",
    "registered by mistake",
    "no student",
    "not interested",
    "language barrier",
    "language barier",
    "lang barrier",
)

HARD_EXCLUDE_KEYWORDS = [
    "open - demo done",
    "demo done",
    "deferred hot",
    "deffered hot",
    "wave form not filled",
    "waveform not filled",
    "wave form",
    "waveform",
    "language barrier",
    "language barier",
    "lang barrier",
    "not interested",
    "invalid lead",
    "invalid",
    "user registered by mistake",
]

TERMINAL_STAGE_KEYWORDS = [
    "won",
    "converted",
    "enrolled",
    "lost",
    "dropped",
    "dead",
    "closed",
]

DEMO_BOOKED_ACTIVITY_NAMES = {
    "book a demo",
    "online counselling session scheduled",
    "dynamic form submission",
}

DEMO_REQUESTED_ACTIVITY_NAMES = {
    "ld - request for online demo",
    "request for online demo info_vmath",
}


def _ist_now() -> datetime:
    return datetime.now(IST_OFFSET)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    for fmt in (
        None,
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%d-%m-%Y %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, x))))


def _default_ist_hour_affinity(hour_ist: int) -> float:
    """Calibrated IST pickup curve from Vedantu LSQ bucket telemetry."""
    if hour_ist == 12:
        return 0.86
    if hour_ist == 14:
        return 0.80
    if hour_ist in (13, 18):
        return 0.76
    if hour_ist in (16, 17, 20):
        return 0.74
    if hour_ist in (15, 19):
        return 0.68
    if hour_ist == 11:
        return 0.45
    if 10 <= hour_ist <= 21:
        return 0.62
    return 0.42


def _ist_window_bucket(hour_ist: int) -> str:
    if hour_ist < 13:
        return "MORNING"
    if hour_ist < 17:
        return "AFTERNOON"
    return "EVENING"


def _extract_call_duration(raw: Dict[str, Any]) -> int:
    for kv in raw.get("Data") or []:
        if isinstance(kv, dict) and kv.get("Key") in ("Duration", "CallDuration", "TalkTime"):
            try:
                return max(0, int(float(kv.get("Value") or 0)))
            except Exception:
                pass
    note = str((raw.get("ActivityFields") or {}).get("ActivityEvent_Note") or "")
    m = re.search(r"Duration\{=\}(\d+)", note)
    return int(m.group(1)) if m else 0


def _extract_call_status(raw: Dict[str, Any]) -> str:
    note = str((raw.get("ActivityFields") or {}).get("ActivityEvent_Note") or "")
    m = re.search(r"Status\{=\}([^\{]+)", note)
    if m:
        return m.group(1).strip()
    for kv in raw.get("Data") or []:
        if isinstance(kv, dict) and kv.get("Key") == "CallType":
            return str(kv.get("Value") or "")
    return ""


class DailyShiftStats:
    """Tracks today's Dials (250+ target), Talktime (2.5h = 9000s target), and 4m+ calls."""

    TARGET_DIALS = 250
    TARGET_TALKTIME_SEC = 9000  # 2.5 hours

    def __init__(self) -> None:
        self.date_ist: str = _ist_now().strftime("%Y-%m-%d")
        self.shift_start_ts: float = datetime.now(timezone.utc).timestamp()
        self.dials: int = 0
        self.connected: int = 0
        self.dnp: int = 0
        self.talktime_sec: int = 0
        self.calls_over_4m: int = 0
        self.load()

    def _roll_day_if_needed(self) -> None:
        today = _ist_now().strftime("%Y-%m-%d")
        if self.date_ist != today:
            self.date_ist = today
            self.shift_start_ts = datetime.now(timezone.utc).timestamp()
            self.dials = 0
            self.connected = 0
            self.dnp = 0
            self.talktime_sec = 0
            self.calls_over_4m = 0
            self.save()

    def load(self) -> None:
        if os.path.exists(DAILY_STATS_PATH):
            try:
                with open(DAILY_STATS_PATH, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("date_ist") == self.date_ist:
                    self.shift_start_ts = float(d.get("shift_start_ts", self.shift_start_ts))
                    self.dials = int(d.get("dials", 0))
                    self.connected = int(d.get("connected", 0))
                    self.dnp = int(d.get("dnp", 0))
                    self.talktime_sec = int(d.get("talktime_sec", 0))
                    self.calls_over_4m = int(d.get("calls_over_4m", 0))
            except Exception:
                pass

    def save(self) -> None:
        try:
            with open(DAILY_STATS_PATH, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "date_ist": self.date_ist,
                        "shift_start_ts": self.shift_start_ts,
                        "dials": self.dials,
                        "connected": self.connected,
                        "dnp": self.dnp,
                        "talktime_sec": self.talktime_sec,
                        "calls_over_4m": self.calls_over_4m,
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

    def record_dial(self, connected: bool, talk_sec: int = 0) -> None:
        self._roll_day_if_needed()
        self.dials += 1
        if connected:
            self.connected += 1
            if talk_sec > 0:
                self.talktime_sec += int(talk_sec)
            if talk_sec >= 240:
                self.calls_over_4m += 1
        else:
            self.dnp += 1
        self.save()

    def resolve_effective_mode(self, configured_mode: str) -> str:
        """
        In AUTO_ADAPTIVE mode:
          - Default is TALK_4M (maximize 4+ minute calls & demos).
          - If elapsed shift >= 90 mins and talktime is < 45% of expected pace
            (over an 8-hour shift toward 2.5h = 9000s) and dials < 250,
            automatically pivot to DIALS_250 catch-up mode!
        """
        self._roll_day_if_needed()
        if configured_mode in ("TALK_4M", "DIALS_250", "FRESH_ASSIGNED"):
            return configured_mode

        elapsed_sec = max(0.0, datetime.now(timezone.utc).timestamp() - self.shift_start_ts)
        if elapsed_sec < 5400:  # First 90 mins: always focus on 4m+ Talktime
            return "TALK_4M"

        if self.talktime_sec >= self.TARGET_TALKTIME_SEC:
            return "TALK_4M"

        shift_fraction = min(1.0, elapsed_sec / (8.0 * 3600.0))
        expected_talk_sec = self.TARGET_TALKTIME_SEC * shift_fraction
        if self.talktime_sec < 0.45 * expected_talk_sec and self.dials < self.TARGET_DIALS:
            return "DIALS_250"

        return "TALK_4M"


class LeadRanker:
    """
    Lightweight Top-50 LeadRanker with 1-hour background refresh,
    recurring overflow queue, and online Bayesian outcome learning.
    """

    TOP_N = 50
    EXPLORE_SLOTS = 5
    REFRESH_INTERVAL_SEC = 3600  # 1 hour

    def __init__(self, client: Optional[LeadSquaredClient] = None) -> None:
        self.client = client
        self.stats = DailyShiftStats()
        self.weights = self._load_weights()
        self.activity_cache: Dict[str, Dict[str, Any]] = self._load_activity_cache()
        self.top_queue: List[Dict[str, Any]] = []
        self.overflow_queue: List[Dict[str, Any]] = []
        self.dialed_in_cycle: set[str] = set()
        self.recent_phones: Dict[str, float] = self._load_recent_calls()
        self.last_refresh_ts: float = 0.0
        self._refresh_lock = asyncio.Lock()
        self._load_cached_queue()

    @staticmethod
    def normalize_phone(phone: str) -> str:
        digits = re.sub(r"\D", "", phone or "")
        return digits[-10:] if len(digits) >= 10 else digits

    def _prune_recent_calls(self, now_ts: Optional[float] = None) -> None:
        now_ts = now_ts or datetime.now(timezone.utc).timestamp()
        cutoff = now_ts - PHONE_COOLDOWN_SECONDS
        expired = [k for k, v in self.recent_phones.items() if v < cutoff]
        for k in expired:
            del self.recent_phones[k]

    def _load_recent_calls(self) -> Dict[str, float]:
        if os.path.exists(RECENT_CALLS_PATH):
            try:
                with open(RECENT_CALLS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cutoff = datetime.now(timezone.utc).timestamp() - PHONE_COOLDOWN_SECONDS
                    return {str(k): float(v) for k, v in data.items() if float(v) >= cutoff}
            except Exception:
                pass
        return {}

    def _save_recent_calls(self) -> None:
        try:
            self._prune_recent_calls()
            with open(RECENT_CALLS_PATH, "w", encoding="utf-8") as f:
                json.dump(self.recent_phones, f)
        except Exception:
            pass

    def is_phone_in_cooldown(self, phone: str) -> int:
        """Return remaining cooldown minutes if phone was dialed within 2 hours, else 0."""
        norm = self.normalize_phone(phone)
        if not norm:
            return 0
        now_ts = datetime.now(timezone.utc).timestamp()
        last_ts = self.recent_phones.get(norm)
        if last_ts and (now_ts - last_ts) < PHONE_COOLDOWN_SECONDS:
            return max(1, int((PHONE_COOLDOWN_SECONDS - (now_ts - last_ts)) // 60) + 1)
        return 0

    def mark_phone_dialed(self, phone: str) -> None:
        norm = self.normalize_phone(phone)
        if not norm:
            return
        self.recent_phones[norm] = datetime.now(timezone.utc).timestamp()
        self._save_recent_calls()

    def _load_weights(self) -> Dict[str, Any]:
        default_hours = {str(h): _default_ist_hour_affinity(h) for h in range(24)}
        default_signals = {
            "demo_booked": 1.55,
            "jee_neet_url": 1.35,
            "high_value_order": 1.30,
            "pricing_page": 0.90,
            "demo_requested": 0.85,
            "checkout": 0.75,
            "product_page": 0.45,
            "paid_intent": 0.55,
            "engagement_pod": 0.45,
            "inbound": 0.70,
            "warmup": 0.55,
            "website": 0.70,
            "callback": 0.95,
            "grade_11": 1.15,
            "grade_13": 0.60,
            "grade_12": 0.30,
            "board_cbse": 0.55,
        }
        if os.path.exists(WEIGHTS_PATH):
            try:
                with open(WEIGHTS_PATH, "r", encoding="utf-8") as f:
                    w = json.load(f)
                return {
                    "hour_profile": {**default_hours, **(w.get("hour_profile") or {})},
                    "signal_weights": {**default_signals, **(w.get("signal_weights") or {})},
                }
            except Exception:
                pass
        return {"hour_profile": default_hours, "signal_weights": default_signals}

    def _save_weights(self) -> None:
        try:
            with open(WEIGHTS_PATH, "w", encoding="utf-8") as f:
                json.dump(self.weights, f, indent=2)
        except Exception:
            pass

    def _load_activity_cache(self) -> Dict[str, Dict[str, Any]]:
        if os.path.exists(ACTIVITY_CACHE_PATH):
            try:
                with open(ACTIVITY_CACHE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_activity_cache(self) -> None:
        try:
            # Keep cache lean (max 800 most recent leads)
            if len(self.activity_cache) > 800:
                keys = list(self.activity_cache.keys())[-800:]
                self.activity_cache = {k: self.activity_cache[k] for k in keys}
            with open(ACTIVITY_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self.activity_cache, f)
        except Exception:
            pass

    def _load_cached_queue(self) -> None:
        if os.path.exists(QUEUE_CACHE_PATH):
            try:
                with open(QUEUE_CACHE_PATH, "r", encoding="utf-8") as f:
                    q = json.load(f)
                self.last_refresh_ts = float(q.get("last_refresh_ts", 0.0))
                self.top_queue = list(q.get("top_queue") or [])
                self.overflow_queue = list(q.get("overflow_queue") or [])
            except Exception:
                pass

    def _save_cached_queue(self) -> None:
        try:
            with open(QUEUE_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "last_refresh_ts": self.last_refresh_ts,
                        "top_queue": self.top_queue,
                        "overflow_queue": self.overflow_queue,
                    },
                    f,
                )
        except Exception:
            pass

    def needs_refresh(self) -> bool:
        if not self.client or not self.client.creds.is_configured():
            return False
        if not self.top_queue and not self.overflow_queue:
            return True
        return (datetime.now(timezone.utc).timestamp() - self.last_refresh_ts) >= self.REFRESH_INTERVAL_SEC

    @staticmethod
    def is_hard_excluded(lead: Dict[str, Any], extra_excludes: Optional[List[str]] = None) -> bool:
        stage = str(lead.get("ProspectStage") or "").strip()
        sub_stage = str(lead.get("mx_Custom_4") or "").strip()
        super_sub = str(lead.get("mx_Custom_12") or "").strip()
        notes = str(lead.get("Notes") or "").strip()
        max_act = str(lead.get("ProspectActivityName_Max") or "").strip()

        stage_low = stage.lower()
        if any(t in stage_low for t in TERMINAL_STAGE_KEYWORDS):
            return True

        combined = f"{stage} {sub_stage} {super_sub}".lower()
        excludes = HARD_EXCLUDE_KEYWORDS + [e.lower() for e in (extra_excludes or []) if e]
        if any(exc in combined for exc in excludes):
            return True

        if "demo done" in f"{notes} {max_act}".lower():
            return True

        return False

    @staticmethod
    def _classify_grade(grade_raw: str) -> int:
        """
        Rank LSQ mx_Grade: 11th highest (3) > 13th (2) > 12th (1) > other (0) > 10th least (-1).
        """
        g = (grade_raw or "").strip().lower()
        if not g:
            return 0
        if re.search(r"\b11(?:th)?\b|\bxi\b", g):
            return 3
        if re.search(r"\b13(?:th)?\b|\bxiii\b", g):
            return 2
        if re.search(r"\b12(?:th)?\b|\bxii\b", g):
            return 1
        if re.search(r"\b10(?:th)?\b|\bx\b", g):
            return -1
        return 0

    @staticmethod
    def _classify_board(board_raw: str) -> int:
        """Rank LSQ mx_Board: CBSE highest (2) > other known board (1) > blank (0)."""
        b = (board_raw or "").strip().lower()
        if not b:
            return 0
        if "cbse" in b:
            return 2
        return 1

    @staticmethod
    def _activity_text_blob(act: Dict[str, Any]) -> str:
        """Flatten activity name, notes, ActivityFields (URLs/custom fields), and Data payloads."""
        parts: List[str] = []
        for k in ("ActivityName", "EventName", "ActivityType", "ActivityNote", "URL", "PageURL", "SourceURL"):
            v = act.get(k)
            if v:
                parts.append(str(v))
        for k in ("ActivityFields", "ActivityData", "Data", "Fields"):
            v = act.get(k)
            if isinstance(v, str):
                parts.append(v)
            elif isinstance(v, dict):
                for dv in v.values():
                    if dv is not None and str(dv).strip():
                        parts.append(str(dv))
            elif isinstance(v, list):
                try:
                    parts.append(json.dumps(v, ensure_ascii=False))
                except Exception:
                    pass
        return " ".join(parts).lower()

    @staticmethod
    def _extract_order_amount_and_free(act: Dict[str, Any], act_blob: str) -> Tuple[Optional[float], bool]:
        """
        Inspect an order/payment/checkout activity for monetary amount.
        Returns (detected_amount_or_None, is_free_zero_order).
        """
        is_free_kw = bool(
            re.search(
                r"\bfree\b|\bzero\s*cost\b|(?:rs\.?|inr|₹)\s*0(?:\.0+)?\b|\b0(?:\.0+)?\s*(?:rs|inr|rupees)\b",
                act_blob,
            )
        )
        amounts: List[float] = []
        af = act.get("ActivityFields") or {}
        if isinstance(af, dict):
            for k, v in af.items():
                kl = str(k).lower()
                if any(t in kl for t in ("amount", "price", "fee", "total", "value", "order")):
                    try:
                        num = float(re.sub(r"[^\d.]", "", str(v or "")))
                        amounts.append(num)
                    except Exception:
                        pass
        for m in re.finditer(
            r"(?:rs\.?|inr|₹|amount|price|fee|order_amount|total)\s*[:=\-]?\s*(\d+(?:\.\d+)?)",
            act_blob,
        ):
            try:
                amounts.append(float(m.group(1)))
            except Exception:
                pass
        if amounts:
            max_amt = max(amounts)
            return max_amt, (max_amt <= 0.0 or is_free_kw)
        return None, is_free_kw

    @staticmethod
    def _has_jee_neet_url(text_low: str) -> bool:
        return bool(re.search(r"\b(?:jee|neet)\b|/(?:jee|neet)|(?:jee|neet)[-_]", text_low))

    @staticmethod
    def _has_pricing_signal(text_low: str) -> bool:
        return bool(
            re.search(
                r"\b(?:pricing|price|fees?|scholarship|emi)\b|plan=|show_bn=|/course/",
                text_low,
            )
        )

    def extract_features(self, lead: Dict[str, Any], activities: List[Dict[str, Any]]) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        now_ist = _ist_now()

        created_dt = _parse_dt(lead.get("CreatedOn"))
        lead_age_hours = max(0.1, (now_utc - created_dt).total_seconds() / 3600.0) if created_dt else 720.0

        demo_booked_hard = 0
        demo_requested_soft = 0
        jee_neet_url_count = 0
        pricing_page_count = 0
        abandoned_checkout_count = 0
        high_value_order_count = 0
        free_order_count = 0
        product_landing_count = 0
        paid_intent_count = 0
        engagement_pod_count = 0
        total_calls = 0
        answered_calls = 0
        inbound_answered_calls = 0
        calls_over_4min = 0
        unanswered_streak = 0
        call_disp_excluded = 0
        called_by_agent = 0
        has_callback_disp = 0
        last_high_intent_dt: Optional[datetime] = None
        last_jee_neet_dt: Optional[datetime] = None
        last_dial_dt: Optional[datetime] = None

        sorted_acts = sorted(
            activities,
            key=lambda a: str(a.get("ActivityDate") or a.get("CreatedOn") or ""),
        )

        for act in sorted_acts:
            act_name = str(act.get("ActivityName") or act.get("EventName") or act.get("ActivityType") or "").strip()
            act_low = act_name.lower()
            act_note = str(act.get("ActivityNote") or "").lower()
            act_blob = self._activity_text_blob(act)
            act_dt = _parse_dt(act.get("ActivityDate") or act.get("CreatedOn"))

            is_hi = False
            if act_low in DEMO_BOOKED_ACTIVITY_NAMES:
                demo_booked_hard += 1
                is_hi = True
            elif act_low in DEMO_REQUESTED_ACTIVITY_NAMES:
                demo_requested_soft += 1
                is_hi = True

            if self._has_jee_neet_url(act_blob):
                jee_neet_url_count += 1
                is_hi = True
                if act_dt and (last_jee_neet_dt is None or act_dt > last_jee_neet_dt):
                    last_jee_neet_dt = act_dt

            if self._has_pricing_signal(act_blob):
                pricing_page_count += 1
                is_hi = True

            if "paid activity" in act_low:
                paid_intent_count += 1
                is_hi = True

            if "engagement_pod" in act_low or "d-1 activity" in act_low or "tp_daily" in act_blob:
                engagement_pod_count += 1
                is_hi = True

            is_order_or_checkout = any(
                k in act_low or k in act_note
                for k in ("checkout", "payment", "cart", "buy now", "not paid order", "order")
            )
            if is_order_or_checkout:
                amt, is_free_ord = self._extract_order_amount_and_free(act, act_blob)
                if is_free_ord or (amt is not None and amt <= 0.0):
                    free_order_count += 1
                elif amt is not None and amt > 999.0:
                    high_value_order_count += 1
                    abandoned_checkout_count += 1
                    is_hi = True
                elif amt is None:
                    abandoned_checkout_count += 1
                    is_hi = True
                else:
                    # Small ticket (1..999): count lightly without high-value boost
                    product_landing_count += 1
            elif str(act.get("EventCode") or "") == "211" or any(
                k in act_low for k in ("landing", "product", "course", "pricing", "brochure")
            ):
                _, is_free_course = self._extract_order_amount_and_free(act, act_blob)
                if is_free_course:
                    free_order_count += 1
                else:
                    product_landing_count += 1
                    is_hi = True

            if is_hi and act_dt and (last_high_intent_dt is None or act_dt > last_high_intent_dt):
                last_high_intent_dt = act_dt

            if "call" in act_low:
                total_calls += 1
                if "debargha" in act_blob or "9635473667" in act_blob:
                    called_by_agent = 1
                if act_dt and (last_dial_dt is None or act_dt > last_dial_dt):
                    last_dial_dt = act_dt
                dur = _extract_call_duration(act)
                c_status = _extract_call_status(act).lower()
                if dur > 0:
                    answered_calls += 1
                    unanswered_streak = 0
                    if dur >= 240:
                        calls_over_4min += 1
                    if "inbound" in act_low:
                        inbound_answered_calls += 1
                elif any(k in c_status for k in ("failure", "notanswered", "missed", "no answer", "rna", "busy", "complete")):
                    if dur == 0:
                        unanswered_streak += 1
                af = act.get("ActivityFields") or {}
                disp_blob = f"{af.get('mx_Custom_10') or ''} {af.get('mx_Custom_12') or ''}".strip().lower()
                if disp_blob and "dnp" not in disp_blob and "noanswer" not in disp_blob and "wrapup timeout" not in disp_blob:
                    if any(k in disp_blob for k in CALL_DISP_EXCLUDE_KEYWORDS):
                        call_disp_excluded = 1
                        has_callback_disp = 0
                    elif any(k in disp_blob for k in ("schedule_callback", "callback_followup", "callback")):
                        call_disp_excluded = 0
                        has_callback_disp = 1
                    elif any(k in disp_blob for k in ("demo", "interested", "follow")):
                        call_disp_excluded = 0

        last_dial_hours_ago = (
            max(0.05, (now_utc - last_dial_dt).total_seconds() / 3600.0) if last_dial_dt else 999.0
        )
        last_dial_window = (
            _ist_window_bucket(last_dial_dt.astimezone(IST_OFFSET).hour) if last_dial_dt else ""
        )

        hours_since_hi = (
            max(0.05, (now_utc - last_high_intent_dt).total_seconds() / 3600.0)
            if last_high_intent_dt
            else 999.0
        )

        source = str(lead.get("mx_Channel_Source") or "").upper()
        grade = str(lead.get("mx_Grade") or "")
        board = str(lead.get("mx_Board") or "")
        stream = str(lead.get("mx_Stream") or "")
        city = str(lead.get("mx_City") or "")
        state_low = str(lead.get("mx_State") or "").strip().lower()
        notes_low = str(lead.get("Notes") or "").lower()

        grade_rank = self._classify_grade(grade)
        board_rank = self._classify_board(board)

        # Pass-1 enrichment from Lead object's max activity fields (when activities not fetched yet)
        if not activities:
            max_act_name = str(lead.get("ProspectActivityName_Max") or "").lower()
            max_act_dt = _parse_dt(lead.get("ProspectActivityDate_Max") or lead.get("LeadLastModifiedOn"))
            if max_act_name in DEMO_BOOKED_ACTIVITY_NAMES:
                demo_booked_hard = max(demo_booked_hard, 1)
            elif max_act_name in DEMO_REQUESTED_ACTIVITY_NAMES:
                demo_requested_soft = max(demo_requested_soft, 1)
            elif any(k in max_act_name for k in ("checkout", "payment", "cart", "buy now")):
                abandoned_checkout_count = max(abandoned_checkout_count, 1)
            elif any(k in max_act_name for k in ("landing", "product", "course", "pricing")):
                product_landing_count = max(product_landing_count, 1)
            if self._has_jee_neet_url(max_act_name) or self._has_jee_neet_url(notes_low):
                jee_neet_url_count = max(jee_neet_url_count, 1)
                if max_act_dt and (last_jee_neet_dt is None or max_act_dt > last_jee_neet_dt):
                    last_jee_neet_dt = max_act_dt
            if max_act_dt and hours_since_hi >= 999.0:
                hours_since_hi = max(0.05, (now_utc - max_act_dt).total_seconds() / 3600.0)

        jee_neet_after_last_call = (
            1
            if (last_jee_neet_dt is not None and (last_dial_dt is None or last_jee_neet_dt > last_dial_dt))
            else 0
        )

        return {
            "current_hour_ist": now_ist.hour,
            "lead_age_hours": lead_age_hours,
            "hours_since_high_intent": hours_since_hi,
            "last_dial_hours_ago": last_dial_hours_ago,
            "last_dial_window": last_dial_window,
            "demo_booked_hard": demo_booked_hard,
            "demo_requested_soft": demo_requested_soft,
            "jee_neet_url_count": jee_neet_url_count,
            "jee_neet_after_last_call": jee_neet_after_last_call,
            "pricing_page_count": pricing_page_count,
            "abandoned_checkout_count": abandoned_checkout_count,
            "high_value_order_count": high_value_order_count,
            "free_order_count": free_order_count,
            "product_landing_count": product_landing_count,
            "paid_intent_count": paid_intent_count,
            "engagement_pod_count": engagement_pod_count,
            "total_calls": total_calls,
            "answered_calls": answered_calls,
            "inbound_answered_calls": inbound_answered_calls,
            "calls_over_4min": calls_over_4min,
            "call_connect_rate": (answered_calls / total_calls) if total_calls > 0 else 0.0,
            "unanswered_streak": unanswered_streak,
            "is_website_source": 1 if "WEBSITE" in source else 0,
            "has_stream": 1 if stream.strip() else 0,
            "has_city": 1 if city.strip() else 0,
            "grade_rank": grade_rank,
            "board_rank": board_rank,
            "call_disp_excluded": call_disp_excluded,
            "called_by_agent": called_by_agent,
            "has_callback_disp": has_callback_disp,
            "is_south_non_cbse": 1 if (state_low in ("tamil nadu", "andhra pradesh", "telangana", "karnataka", "kerala", "puducherry") and board_rank != 2) else 0,
        }

    def score_features(self, feat: Dict[str, Any], effective_mode: str) -> Tuple[float, float, float, List[str]]:
        """
        Return (composite_score_0_100, p_pickup, p_talk_4m, reasons).
        """
        hour_key = str(feat["current_hour_ist"])
        base_p = float(self.weights["hour_profile"].get(hour_key, _default_ist_hour_affinity(feat["current_hour_ist"])))

        tot_calls = feat["total_calls"]
        ans_calls = feat["answered_calls"]
        connect_rate = feat["call_connect_rate"]
        streak = feat["unanswered_streak"]
        h_intent = feat["hours_since_high_intent"]

        p_pick = base_p
        if tot_calls > 0:
            p_pick = 0.65 * base_p + 0.35 * max(0.25, min(0.95, connect_rate + 0.25))
        if feat.get("has_callback_disp", 0):
            p_pick += 0.12

        if feat["inbound_answered_calls"] >= 1:
            p_pick += 0.14
        elif ans_calls >= 1:
            p_pick += 0.06
        if streak >= 3 and h_intent > 6.0:
            p_pick *= math.exp(-0.25 * (streak - 2))

        is_dnp_10_plus = (streak >= 10) or (tot_calls >= 10 and ans_calls == 0)
        has_post_call_jee_neet = feat.get("jee_neet_after_last_call", 0) > 0

        # Smart Time-Window Rechurning:
        # If lead had an unanswered dial < 2.5h ago in the SAME IST window, defer to next window
        cur_window = _ist_window_bucket(feat["current_hour_ist"])
        if streak > 0 and feat.get("last_dial_hours_ago", 999.0) < 2.5 and feat.get("last_dial_window") == cur_window:
            p_pick *= 0.45

        if is_dnp_10_plus and not has_post_call_jee_neet:
            # 10+ DNP without any JEE/NEET activity after last call -> very low connectivity
            p_pick = round(max(0.05, min(0.12, p_pick * 0.25)), 4)
        else:
            p_pick = round(max(0.10, min(0.96, p_pick)), 4)

        # Sub-model B: P(Talk > 4m)
        sw = self.weights["signal_weights"]
        lam = math.log(2.0) / 12.0
        decay = math.exp(-lam * min(h_intent, 240.0))
        intent_mult = 0.20 + 0.80 * decay

        logit = -1.15
        reasons: List[str] = []

        if feat.get("high_value_order_count", 0) > 0:
            logit += min(1.60, (sw.get("high_value_order", 1.30) + 0.15 * (feat["high_value_order_count"] - 1)) * intent_mult)
            reasons.append("Order > ₹999")

        if feat.get("jee_neet_url_count", 0) > 0:
            logit += min(1.60, (sw["jee_neet_url"] + 0.15 * (feat["jee_neet_url_count"] - 1)) * intent_mult)
            if has_post_call_jee_neet and tot_calls > 0:
                logit += 0.55
                reasons.append("Post-Call JEE/NEET")
            else:
                reasons.append("JEE/NEET URL")

        if is_dnp_10_plus and not has_post_call_jee_neet:
            logit -= 1.75
            reasons.append("10+ DNP (Low Connect)")

        if feat.get("free_order_count", 0) > 0 and feat.get("high_value_order_count", 0) == 0 and feat.get("jee_neet_url_count", 0) == 0:
            logit -= 0.55
            reasons.append("Free/₹0 Order")

        if feat.get("pricing_page_count", 0) > 0:
            logit += min(1.20, (sw["pricing_page"] + 0.12 * (feat["pricing_page_count"] - 1)) * intent_mult)
            reasons.append("Pricing/Plan View")

        if feat["demo_booked_hard"] > 0:
            logit += sw["demo_booked"] * intent_mult
            reasons.append("Demo Booked")
        elif feat["demo_requested_soft"] > 0:
            logit += sw["demo_requested"] * intent_mult
            reasons.append("Demo Requested")

        if feat["abandoned_checkout_count"] > 0:
            logit += min(1.30, (sw["checkout"] + 0.15 * (feat["abandoned_checkout_count"] - 1)) * intent_mult)
            reasons.append("Checkout Intent")

        if feat["product_landing_count"] > 0:
            logit += min(0.85, feat["product_landing_count"] * sw["product_page"] * intent_mult)
            if not feat["abandoned_checkout_count"] and not feat.get("pricing_page_count"):
                reasons.append("Product Page")

        if feat.get("paid_intent_count", 0) > 0:
            logit += min(0.80, feat["paid_intent_count"] * sw["paid_intent"] * intent_mult)
            reasons.append("Paid Ad Signup")

        if feat.get("engagement_pod_count", 0) > 0:
            logit += min(0.75, feat["engagement_pod_count"] * sw["engagement_pod"] * intent_mult)
            reasons.append("Active POD/App")

        if feat.get("has_callback_disp", 0):
            logit += sw.get("callback", 0.95)
            reasons.append("Callback Due")

        if feat["inbound_answered_calls"] >= 1:
            logit += sw["inbound"]
            reasons.append("Inbound Callback")
        elif 1 <= ans_calls <= 3:
            logit += sw["warmup"]
            reasons.append(f"Warm-up ({ans_calls}x)")
        elif tot_calls == 0 and feat["lead_age_hours"] <= 48.0:
            logit += 0.65 * math.exp(-lam * feat["lead_age_hours"])
            reasons.append("Fresh Untouched")

        # Grade priority: 11th (highest) > 13th > 12th > 10th (least)
        grade_rank = feat.get("grade_rank", 0)
        if grade_rank == 3:
            logit += sw["grade_11"]
            reasons.append("Grade 11")
        elif grade_rank == 2:
            logit += sw["grade_13"]
            reasons.append("Grade 13")
        elif grade_rank == 1:
            logit += sw["grade_12"]
            reasons.append("Grade 12")
        elif grade_rank == -1:
            logit -= 0.95
            reasons.append("Grade 10 (Low)")

        # Board priority: CBSE highest > other board
        board_rank = feat.get("board_rank", 0)
        if board_rank == 2:
            logit += sw["board_cbse"]
            reasons.append("CBSE")
        elif board_rank == 1:
            logit += 0.10

        if feat["is_website_source"]:
            logit += sw["website"]
            reasons.append("WEBSITE")
        if feat["has_stream"]:
            logit += 0.35
        if feat["has_city"]:
            logit += 0.20
        if feat.get("is_south_non_cbse", 0) and feat.get("calls_over_4min", 0) == 0:
            logit -= 0.25
        if feat["calls_over_4min"] > 0:
            logit += 0.30
            reasons.append("Prior 4m+ Talker")

        p_talk = round(_sigmoid(logit), 4)

        if effective_mode == "DIALS_250":
            # Velocity mode: prioritize highest pickup probability & fresh untouched leads
            fresh_bonus = 1.25 if tot_calls == 0 else 1.0
            raw = (0.72 * p_pick + 0.28 * p_talk) * fresh_bonus
            score = round(min(99.9, raw * 100.0), 2)
        else:
            # TALK_4M mode: multiplicative P(Pick Up) * P(Talk > 4m)
            score = round(min(99.9, (p_pick * p_talk) * 145.0), 2)

        return score, p_pick, p_talk, reasons[:3]

    async def _refresh_fresh_assigned(
        self,
        extra_excludes: Optional[List[str]] = None,
        log_fn=None,
        status_fn=None,
    ) -> int:
        """
        FRESH_ASSIGNED mode:
        Find all leads currently in Opportunity Sub-Stage == 'Assigned' with
        0 call activities by Debargha Datta (not yet called by you).
        """
        if log_fn:
            log_fn("LeadRanker: Scanning for Fresh Untouched Assigned leads...", "INFO")
        if status_fn:
            status_fn("✨ SCANNING UNTOUCHED ASSIGNED...")

        raw_leads = await self.client.fetch_leads(lookback_days=60, page_size=100, max_pages=6)
        eligible: List[Dict[str, Any]] = []
        for ld in raw_leads:
            pid = str(ld.get("ProspectID") or "").strip()
            phone = str(ld.get("Phone") or "").strip()
            if not pid or not phone:
                continue
            if self.is_hard_excluded(ld, extra_excludes):
                continue
            if self.is_phone_in_cooldown(phone) > 0:
                continue
            eligible.append(ld)

        # Prioritize leads whose max activity or recency suggests Assigned / uncalled first
        def _fresh_hint(ld_item: Dict[str, Any]) -> Tuple[int, str]:
            max_act = str(ld_item.get("ProspectActivityName_Max") or "").lower()
            hint = 1 if any(k in max_act for k in ("assignment", "opportunity", "landing", "paid")) else 0
            return (hint, str(ld_item.get("LeadLastModifiedOn") or ""))

        eligible.sort(key=_fresh_hint, reverse=True)

        to_fetch: List[Dict[str, Any]] = []
        for ld in eligible:
            pid = str(ld["ProspectID"])
            mod = str(ld.get("LeadLastModifiedOn") or "")
            cached = self.activity_cache.get(pid)
            if (
                not cached
                or cached.get("mod") != mod
                or cached.get("v") != FEATURE_SCHEMA_VERSION
                or "opp_sub" not in cached
            ):
                to_fetch.append(ld)
            if len(to_fetch) >= 60:
                break

        if to_fetch:
            done_cnt = 0
            total_cnt = len(to_fetch)

            async def _fetch_opp_and_acts(ld_item: Dict[str, Any]):
                nonlocal done_cnt
                pid = str(ld_item["ProspectID"])
                mod = str(ld_item.get("LeadLastModifiedOn") or "")
                opp_sub = ""
                try:
                    opps = await self.client.fetch_lead_opportunities(pid)
                    if opps:
                        opp_sub = str(opps[0].get("mx_Custom_2") or opps[0].get("mx_Custom_4") or "").strip()
                except Exception:
                    pass
                try:
                    acts = await self.client.fetch_lead_activities(pid, max_items=25)
                    feat = self.extract_features(ld_item, acts)
                except Exception:
                    feat = self.extract_features(ld_item, [])
                self.activity_cache[pid] = {
                    "mod": mod,
                    "v": FEATURE_SCHEMA_VERSION,
                    "opp_sub": opp_sub,
                    "feat": feat,
                }
                done_cnt += 1
                if status_fn and (done_cnt % 10 == 0 or done_cnt == total_cnt):
                    status_fn(f"✨ CHECKING ASSIGNED ({done_cnt}/{total_cnt})...")

            await asyncio.gather(*(_fetch_opp_and_acts(x) for x in to_fetch))
            self._save_activity_cache()

        scored: List[Dict[str, Any]] = []
        seen_phones: set[str] = set()
        for ld in eligible:
            pid = str(ld["ProspectID"])
            phone = str(ld.get("Phone") or "").strip()
            norm_phone = self.normalize_phone(phone)
            if self.is_phone_in_cooldown(phone) > 0:
                continue
            cached = self.activity_cache.get(pid)
            if not cached or cached.get("v") != FEATURE_SCHEMA_VERSION:
                continue
            opp_sub = str(cached.get("opp_sub") or "").strip()
            if opp_sub.lower() != "assigned":
                continue
            feat = cached.get("feat") or {}
            if feat.get("called_by_agent", 0) > 0:
                continue
            if feat.get("call_disp_excluded", 0) > 0:
                continue
            if feat.get("last_dial_hours_ago", 999.0) < 2.0:
                continue
            if norm_phone and norm_phone in seen_phones:
                continue
            if norm_phone:
                seen_phones.add(norm_phone)

            score, p_pick, p_talk, reasons = self.score_features(feat, "TALK_4M")
            name = str(ld.get("FirstName") or ld.get("mx_First_Name_Custom") or "Lead").strip()
            scored.append(
                {
                    "prospect_id": pid,
                    "name": name,
                    "phone": phone,
                    "norm_phone": norm_phone,
                    "stage": opp_sub,
                    "sub_stage": opp_sub,
                    "super_sub_stage": str(ld.get("mx_Custom_12") or "").strip(),
                    "score": score,
                    "p_pickup": p_pick,
                    "p_talk_4m": p_talk,
                    "reasons": ["Untouched Assigned"] + reasons[:2],
                    "feat": feat,
                }
            )

        scored.sort(key=lambda x: x["score"], reverse=True)
        self.top_queue = scored
        self.overflow_queue = []
        self.dialed_in_cycle.clear()
        self.last_refresh_ts = datetime.now(timezone.utc).timestamp()
        self._save_cached_queue()

        if scored:
            if log_fn:
                log_fn(f"LeadRanker: Found {len(scored)} Fresh Untouched Assigned leads!", "OK")
        else:
            if log_fn:
                log_fn("LeadRanker: No untouched Assigned leads found.", "WARN")
            if status_fn:
                status_fn("✨ NO UNTOUCHED ASSIGNED LEADS")
        return len(self.top_queue)

    async def refresh_top_50(
        self,
        configured_mode: str = "AUTO_ADAPTIVE",
        extra_excludes: Optional[List[str]] = None,
        log_fn=None,
        status_fn=None,
    ) -> int:
        """
        Two-pass fast Top-50 sync (~5-8s even on cold start):
          1. Fetch recent leads (400 max) and pre-score immediately from Lead fields + cache.
          2. Concurrently fetch activities ONLY for the top 25 uncached candidates.
          3. Re-score and lock in Top-50 (85/15 Exploit/Explore) + recurring overflow.
        """
        if not self.client or not self.client.creds.is_configured():
            return 0
        if self._refresh_lock.locked():
            return len(self.top_queue)

        async with self._refresh_lock:
            eff_mode = self.stats.resolve_effective_mode(configured_mode)
            if eff_mode == "FRESH_ASSIGNED":
                return await self._refresh_fresh_assigned(extra_excludes=extra_excludes, log_fn=log_fn, status_fn=status_fn)

            if log_fn:
                log_fn(f"LeadRanker: Syncing LSQ leads for Top-50 ({eff_mode})...", "INFO")
            if status_fn:
                status_fn("🧠 FETCHING LSQ LEADS...")

            raw_leads = await self.client.fetch_leads(lookback_days=30, page_size=100, max_pages=4)
            eligible: List[Dict[str, Any]] = []
            for ld in raw_leads:
                pid = str(ld.get("ProspectID") or "").strip()
                phone = str(ld.get("Phone") or "").strip()
                if not pid or not phone:
                    continue
                if self.is_hard_excluded(ld, extra_excludes):
                    continue
                eligible.append(ld)

            # Pass 1: Instant pre-score to identify top 25 uncached candidates
            pre_scored: List[Tuple[float, Dict[str, Any]]] = []
            for ld in eligible:
                pid = str(ld["ProspectID"])
                mod = str(ld.get("LeadLastModifiedOn") or "")
                cached = self.activity_cache.get(pid)
                if cached and cached.get("mod") == mod and cached.get("v") == FEATURE_SCHEMA_VERSION:
                    if cached.get("feat", {}).get("call_disp_excluded", 0):
                        continue
                    feat = cached["feat"]
                else:
                    feat = self.extract_features(ld, [])
                s, _, _, _ = self.score_features(feat, eff_mode)
                pre_scored.append((s, ld))

            pre_scored.sort(key=lambda pair: pair[0], reverse=True)

            to_fetch: List[Dict[str, Any]] = []
            for _, ld in pre_scored:
                pid = str(ld["ProspectID"])
                mod = str(ld.get("LeadLastModifiedOn") or "")
                cached = self.activity_cache.get(pid)
                if not cached or cached.get("mod") != mod or cached.get("v") != FEATURE_SCHEMA_VERSION:
                    to_fetch.append(ld)
                if len(to_fetch) >= 40:
                    break

            # Pass 2: Concurrent activity fetch for top 25 uncached candidates (~4s)
            if to_fetch:
                done_cnt = 0
                total_cnt = len(to_fetch)

                async def _fetch_one(ld_item: Dict[str, Any]):
                    nonlocal done_cnt
                    pid = str(ld_item["ProspectID"])
                    mod = str(ld_item.get("LeadLastModifiedOn") or "")
                    try:
                        acts = await self.client.fetch_lead_activities(pid, max_items=25)
                        feat = self.extract_features(ld_item, acts)
                        opp_info = await self.resolve_relevant_opportunity(pid, extra_excludes=extra_excludes)
                        opp_excl = 1 if (opp_info and opp_info.get("excluded")) else 0
                        opp_sub = (opp_info or {}).get("sub_stage", "")
                        self.activity_cache[pid] = {
                            "mod": mod,
                            "v": FEATURE_SCHEMA_VERSION,
                            "opp_sub": opp_sub,
                            "opp_excl": opp_excl,
                            "feat": feat,
                        }
                    except Exception:
                        if pid not in self.activity_cache or self.activity_cache[pid].get("v") != FEATURE_SCHEMA_VERSION:
                            self.activity_cache[pid] = {"mod": mod, "v": FEATURE_SCHEMA_VERSION, "feat": self.extract_features(ld_item, [])}
                    done_cnt += 1
                    if status_fn and (done_cnt % 5 == 0 or done_cnt == total_cnt):
                        status_fn(f"🧠 RANKING TOP-50 ({done_cnt}/{total_cnt})...")

                await asyncio.gather(*(_fetch_one(x) for x in to_fetch))
                self._save_activity_cache()

            scored: List[Dict[str, Any]] = []
            seen_phones: set[str] = set()
            for ld in eligible:
                pid = str(ld["ProspectID"])
                phone = str(ld.get("Phone") or "").strip()
                norm_phone = self.normalize_phone(phone)
                if self.is_phone_in_cooldown(phone) > 0:
                    continue

                cached = self.activity_cache.get(pid)
                feat = (
                    cached["feat"]
                    if (cached and cached.get("v") == FEATURE_SCHEMA_VERSION)
                    else self.extract_features(ld, [])
                )
                # Also skip if LSQ activity shows a dial within the last 2 hours
                if feat.get("last_dial_hours_ago", 999.0) < 2.0:
                    continue
                # Skip leads whose Opportunity is already excluded (Demo Done / Deferred Hot / Won / Lost)
                if cached and cached.get("v") == FEATURE_SCHEMA_VERSION and cached.get("opp_excl"):
                    continue
                # Skip leads whose call logs already show Invalid Lead / Not Interested / Language Barrier
                if feat.get("call_disp_excluded", 0):
                    continue

                score, p_pick, p_talk, reasons = self.score_features(feat, eff_mode)

                name = str(ld.get("FirstName") or ld.get("mx_First_Name_Custom") or "Lead").strip()
                scored.append(
                    {
                        "prospect_id": pid,
                        "name": name,
                        "phone": phone,
                        "norm_phone": norm_phone,
                        "stage": str(ld.get("ProspectStage") or "").strip(),
                        "sub_stage": str(ld.get("mx_Custom_4") or "").strip(),
                        "super_sub_stage": str(ld.get("mx_Custom_12") or "").strip(),
                        "score": score,
                        "p_pickup": p_pick,
                        "p_talk_4m": p_talk,
                        "total_calls": feat["total_calls"],
                        "reasons": reasons,
                        "feat": feat,
                    }
                )

            scored.sort(key=lambda x: x["score"], reverse=True)

            # Deduplicate by 10-digit phone number (keep highest-scoring lead per phone)
            deduped: List[Dict[str, Any]] = []
            for item in scored:
                np = item.get("norm_phone") or item["prospect_id"]
                if np in seen_phones:
                    continue
                seen_phones.add(np)
                deduped.append(item)
            scored = deduped

            # 85/15 Exploit/Explore split for Top-50
            exploit_count = self.TOP_N - self.EXPLORE_SLOTS
            exploit = scored[:exploit_count]
            exploit_ids = {x["prospect_id"] for x in exploit}

            explore_pool = [
                x for x in scored[exploit_count:]
                if x["prospect_id"] not in exploit_ids and x["total_calls"] <= 1
            ]
            explore = explore_pool[: self.EXPLORE_SLOTS]
            top_50 = exploit + explore
            top_ids = {x["prospect_id"] for x in top_50}
            overflow = [x for x in scored if x["prospect_id"] not in top_ids]

            self.top_queue = top_50
            self.overflow_queue = overflow
            self.dialed_in_cycle.clear()
            self.last_refresh_ts = datetime.now(timezone.utc).timestamp()
            self._save_cached_queue()

            if log_fn:
                log_fn(
                    f"LeadRanker: Ready Top {len(self.top_queue)} (+{len(self.overflow_queue)} recurring) | Mode={eff_mode}",
                    "OK",
                )

            # Background enrichment for remaining uncached leads (silently enriches while user dials)
            remaining_uncached = [
                ld for _, ld in pre_scored[25:125]
                if str(ld["ProspectID"]) not in self.activity_cache
                or self.activity_cache[str(ld["ProspectID"])].get("mod") != str(ld.get("LeadLastModifiedOn") or "")
            ]
            if remaining_uncached:
                asyncio.create_task(self._enrich_background(remaining_uncached))

            return len(self.top_queue)

    async def _enrich_background(self, leads_batch: List[Dict[str, Any]]) -> None:
        """Silently enrich remaining leads in the background while user dials."""
        for ld in leads_batch:
            if not self.client:
                return
            pid = str(ld["ProspectID"])
            mod = str(ld.get("LeadLastModifiedOn") or "")
            try:
                acts = await self.client.fetch_lead_activities(pid, max_items=25)
                self.activity_cache[pid] = {"mod": mod, "v": FEATURE_SCHEMA_VERSION, "feat": self.extract_features(ld, acts)}
            except Exception:
                pass
            await asyncio.sleep(0.75)
        self._save_activity_cache()

    def pop_next_lead(self) -> Optional[Dict[str, Any]]:
        """Pop highest-ranked undialed lead from Top-50 (skipping any phone in 2-hour cooldown)."""
        while self.top_queue:
            item = self.top_queue.pop(0)
            if item["prospect_id"] in self.dialed_in_cycle:
                continue
            if self.is_phone_in_cooldown(item.get("phone", "")) > 0:
                continue
            self.dialed_in_cycle.add(item["prospect_id"])
            self._save_cached_queue()
            return item

        while self.overflow_queue:
            item = self.overflow_queue.pop(0)
            if item["prospect_id"] in self.dialed_in_cycle:
                continue
            if self.is_phone_in_cooldown(item.get("phone", "")) > 0:
                continue
            self.dialed_in_cycle.add(item["prospect_id"])
            self._save_cached_queue()
            return item

        return None

    def record_call_outcome(
        self,
        lead_item: Optional[Dict[str, Any]],
        connected: bool,
        talk_sec: int = 0,
    ) -> None:
        """Update daily KPI stats and online self-learning weights after each call."""
        self.stats.record_dial(connected, talk_sec)

        hour_key = str(_ist_now().hour)
        cur_p = float(self.weights["hour_profile"].get(hour_key, 0.65))
        target_p = 1.0 if connected else 0.0
        self.weights["hour_profile"][hour_key] = round(max(0.15, min(0.95, 0.92 * cur_p + 0.08 * target_p)), 4)

        if lead_item and isinstance(lead_item.get("feat"), dict):
            feat = lead_item["feat"]
            sw = self.weights["signal_weights"]

            # Continuous reward: 4m+ talk (1.0), 1-4m (0.60), brief (0.25), DNP (0.0)
            if connected and talk_sec >= 240:
                y = 1.0
            elif connected and talk_sec >= 60:
                y = 0.60
            elif connected:
                y = 0.25
            else:
                y = 0.0

            p_pred = float(lead_item.get("p_talk_4m", 0.35))
            lr = 0.08
            delta = lr * (y - p_pred)

            signal_checks = [
                ("demo_booked", feat.get("demo_booked_hard", 0) > 0, 0.4, 2.5),
                ("demo_requested", feat.get("demo_requested_soft", 0) > 0, 0.2, 2.0),
                ("jee_neet_url", feat.get("jee_neet_url_count", 0) > 0, 0.6, 2.5),
                ("high_value_order", feat.get("high_value_order_count", 0) > 0, 0.6, 2.5),
                ("pricing_page", feat.get("pricing_page_count", 0) > 0, 0.3, 2.2),
                ("checkout", feat.get("abandoned_checkout_count", 0) > 0, 0.25, 2.0),
                ("product_page", feat.get("product_landing_count", 0) > 0, 0.15, 1.5),
                ("paid_intent", feat.get("paid_intent_count", 0) > 0, 0.15, 1.5),
                ("engagement_pod", feat.get("engagement_pod_count", 0) > 0, 0.15, 1.5),
                ("inbound", feat.get("inbound_answered_calls", 0) >= 1, 0.2, 1.8),
                ("warmup", 1 <= feat.get("answered_calls", 0) <= 3, 0.15, 1.5),
                ("website", feat.get("is_website_source", 0) > 0, 0.1, 1.2),
                ("board_cbse", feat.get("board_rank", 0) == 2, 0.35, 1.5),
                ("grade_11", feat.get("grade_rank", 0) == 3, 0.80, 1.8),
                ("grade_13", feat.get("grade_rank", 0) == 2, 0.35, 1.3),
                ("grade_12", feat.get("grade_rank", 0) == 1, 0.10, 1.0),
            ]
            for key, active, lo, hi in signal_checks:
                if active and key in sw:
                    sw[key] = round(max(lo, min(hi, float(sw[key]) + delta)), 4)

            # Enforce domain invariants: Grade 11 (highest) > Grade 13 > Grade 12
            sw["grade_13"] = round(max(sw["grade_13"], sw["grade_12"] + 0.15), 4)
            sw["grade_11"] = round(max(sw["grade_11"], sw["grade_13"] + 0.25), 4)

        self._save_weights()

    async def fetch_latest_call_duration_sec(self, prospect_id: str, max_age_sec: int = 900) -> int:
        """
        Fetch the most recent Outbound Phone Call Activity from LSQ for accurate
        MCUBE-recorded talktime (returns 0 if not yet synced or unavailable).
        """
        if not self.client or not prospect_id:
            return 0
        try:
            acts = await self.client.fetch_lead_activities(prospect_id, max_items=10)
        except Exception:
            return 0
        now_utc = datetime.now(timezone.utc)
        for act in acts:
            ev = str(act.get("EventName") or act.get("ActivityName") or "").lower()
            if "outbound" not in ev and "call" not in ev:
                continue
            dt = _parse_dt(act.get("CreatedOn") or act.get("ActivityDate"))
            if dt and (now_utc - dt).total_seconds() > max_age_sec:
                continue
            dur = _extract_call_duration(act)
            if dur <= 0:
                af = act.get("ActivityFields") or {}
                try:
                    dur = max(0, int(float(af.get("mx_Custom_3") or 0)))
                except Exception:
                    dur = 0
            if dur > 0:
                return dur
        return 0

    @staticmethod
    def _score_opportunity_candidate(opp: Dict[str, Any]) -> Tuple[int, float]:
        """Rank non-excluded Opportunities by Open status, owner, actionable sub-stage, and recency."""
        status = str(opp.get("Status") or "").strip().lower()
        sub2 = str(opp.get("mx_Custom_2") or "").strip().lower()
        sub4 = str(opp.get("mx_Custom_4") or "").strip().lower()
        sub_blob = f"{sub2} {sub4}"
        owner_blob = f"{opp.get('OwnerName') or ''} {opp.get('PAOwnerEmail') or ''}".lower()

        pts = 0
        if "open" in status:
            pts += 50
        if "debargha" in owner_blob:
            pts += 30
        if any(k in sub_blob for k in ("demo to be booked", "hot", "callback")):
            pts += 25
        elif any(k in sub_blob for k in ("lead connected", "assigned")):
            pts += 15
        elif "non contact" in sub_blob:
            pts += 5

        mod_dt = _parse_dt(opp.get("PAModifiedOn") or opp.get("ModifiedOn") or opp.get("CreatedOn"))
        ts = mod_dt.timestamp() if mod_dt else 0.0
        return (pts, ts)

    async def resolve_relevant_opportunity(
        self, prospect_id: str, extra_excludes: Optional[List[str]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch Opportunities for a Lead and return the MOST sales-relevant active Opportunity
        (checking mx_Custom_2, mx_Custom_4, mx_Custom_12, Status, and ranking by stage/owner/recency).
        """
        if not self.client:
            return None
        try:
            opps = await self.client.fetch_lead_opportunities(prospect_id)
        except Exception:
            return None

        if not opps:
            return None

        excludes = HARD_EXCLUDE_KEYWORDS + TERMINAL_STAGE_KEYWORDS + [e.lower() for e in (extra_excludes or []) if e]
        candidates: List[Tuple[Tuple[int, float], Dict[str, Any]]] = []
        for opp in opps:
            opp_id = str(opp.get("OpportunityId") or "").strip()
            if not opp_id:
                continue
            status = str(opp.get("Status") or "").strip()
            reason = str(opp.get("StatusReason") or "").strip()
            sub2 = str(opp.get("mx_Custom_2") or "").strip()
            sub4 = str(opp.get("mx_Custom_4") or "").strip()
            sub = sub2 or sub4
            super_sub = str(opp.get("mx_Custom_12") or "").strip()
            blob = f"{status} {reason} {sub2} {sub4} {super_sub}".lower()
            if any(exc in blob for exc in excludes):
                continue
            candidates.append((
                self._score_opportunity_candidate(opp),
                {
                    "opportunity_id": opp_id,
                    "status": f"{status} - {sub}".strip(" -") if sub else (f"{status} - {reason}".strip(" -") if reason else status),
                    "sub_stage": sub,
                    "super_sub_stage": super_sub,
                },
            ))

        if not candidates:
            return {"excluded": True}
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]
