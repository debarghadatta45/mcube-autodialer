"""
Offline Local Call Audio Classifier Sidecar (100% On-Device, Zero Cloud PII)
===========================================================================
Runs on http://127.0.0.1:9225 alongside MCUBE_AutoDialer.exe (keeping the .exe
lean at ~55 MB). Captures Windows WASAPI loopback audio during a connected call,
transcribes 100% offline using faster-whisper (base/int8), and classifies the
call into exact MCUBE Disposition Form labels (#l1 / #l2) for agent confirmation.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

PORT = 9225
WHISPER_MODEL_SIZE = os.environ.get("MCUBE_WHISPER_MODEL", "base")

# Exact 4-level MCUBE Disposition rules: (l1, default_l2, base_conf, patterns, sub_l2_overrides)
CLASSIFIER_RULES: List[Tuple[str, str, float, List[str], List[Tuple[str, str]]]] = [
    (
        "Language Barrier",
        "Others",
        0.90,
        [
            r"\btamil\b", r"\btelugu\b", r"\btelegu\b", r"\bkannada\b", r"\bmalayalam\b",
            r"\bmarathi\b", r"\bbengali\b", r"\bgujarati\b", r"\bdon'?t understand\b",
            r"\bno hindi\b", r"\bno english\b", r"\blanguage\b",
        ],
        [
            (r"\btamil\b", "Tamil"),
            (r"\btelugu\b|\btelegu\b", "Telugu"),
            (r"\bkannada\b", "Kannada"),
            (r"\bmalayalam\b", "Malayalam"),
            (r"\bbengali\b", "Bengali"),
            (r"\bmarathi\b", "Marathi"),
            (r"\bgujarati\b", "Gujarati"),
            (r"\bhindi\b", "Hindi"),
        ],
    ),
    (
        "Invalid Lead",
        "Wrong_Invalid No",
        0.90,
        [
            r"\bwrong number\b", r"\bwrong person\b", r"\binvalid\b", r"\bnot my name\b",
            r"\bdid not register\b", r"\bdidn'?t register\b", r"\bby mistake\b",
            r"\bno student\b", r"\bteacher\b", r"\bcollege\b", r"\bgraduat",
        ],
        [
            (r"\bcollege\b|\bgraduat|\bb\.?tech\b|\bdegree\b", "Greater Than 13th Grade"),
            (r"\bteacher\b", "Teacher Enquiry"),
            (r"\bno student\b", "No student"),
            (r"\bby mistake\b|\bdidn'?t register\b|\bdid not register\b", "User registered by mistake"),
        ],
    ),
    (
        "Demo Booked",
        "Demo Scheduled",
        0.85,
        [
            r"\bbook(?:ed)? (?:a )?demo\b", r"\bschedule(?:d)? demo\b", r"\bsend (?:the )?link\b",
            r"\bjoin (?:the )?(?:demo|session|class)\b", r"\bdemo\b.*\btomorrow\b",
        ],
        [
            (r"\bconfirm", "Demo Confirmed"),
        ],
    ),
    (
        "Deferred Hot_3 months",
        "After Board Exams",
        0.82,
        [
            r"\bafter (?:2|3|two|three) months\b", r"\bnext year\b", r"\bnext session\b",
            r"\bafter exams?\b", r"\bafter boards?\b",
        ],
        [],
    ),
    (
        "schedule_callback",
        "Callback_Followup",
        0.84,
        [
            r"\bcall (?:me )?(?:back|later|tomorrow|evening|morning)\b",
            r"\bbusy right now\b", r"\bin a class\b", r"\bin school\b",
            r"\bdriving\b", r"\bcall after\b",
        ],
        [
            (r"\bwarm\b", "WFC_Warm Followup"),
        ],
    ),
    (
        "Not Interested",
        "Not Interested in Counselling",
        0.84,
        [
            r"\bnot interested\b", r"\bno thanks?\b", r"\bdon'?t call\b",
            r"\balready joined\b", r"\ballen\b", r"\baakash\b", r"\bphysics wallah\b",
            r"\bpw\b", r"\bunacademy\b", r"\bfree class\b", r"\bexpensive\b",
        ],
        [
            (r"\ballen\b|\baakash\b|\boffline\b", "Engaged in Offline Tuitions"),
            (r"\bphysics wallah\b|\bpw\b|\bunacademy\b|\bonline\b", "Engaged in Online Tuitions"),
            (r"\bfree class\b", "Looking For Free Classes_Short Courses"),
            (r"\bexpensive\b|\bprice\b|\bfee", "Customer feels the product is expensive"),
            (r"\bparent\b", "Parent Not Interested"),
        ],
    ),
]


POSITIVE_VOICE_PATTERNS: Dict[str, Tuple[float, List[str]]] = {
    "asked_fee_pricing": (0.28, [r"\bfees?\b", r"\bpric(?:e|ing)\b", r"\bcost\b", r"\bemi\b", r"\bdiscount\b", r"\bscholarship\b", r"\bhow much\b"]),
    "asked_batch_demo": (0.28, [r"\bdemo\b", r"\btrial\b", r"\bcounselling\b", r"\bbatch\b", r"\btiming\b", r"\bsyllabus\b", r"\blive class\b", r"\bteacher\b"]),
    "parent_or_exam_context": (0.18, [r"\bparent\b", r"\bfather\b", r"\bmother\b", r"\b11th\b", r"\b12th\b", r"\b13th\b", r"\bjee\b", r"\bneet\b", r"\bcbse\b"]),
    "asked_callback": (0.16, [r"\bcall (?:me )?(?:back|later|tomorrow|evening|morning)\b", r"\bafter school\b", r"\bbusy right now\b"]),
}

NEGATIVE_VOICE_PATTERNS: Dict[str, Tuple[float, List[str]]] = {
    "wrong_invalid": (0.45, [r"\bwrong number\b", r"\bwrong person\b", r"\bnot my name\b", r"\bdidn'?t register\b", r"\bby mistake\b"]),
    "language_barrier": (0.45, [r"\btamil\b", r"\btelugu\b", r"\btelegu\b", r"\bkannada\b", r"\bmalayalam\b", r"\bdon'?t understand\b"]),
    "hard_rejection": (0.40, [r"\bnot interested\b", r"\balready joined\b", r"\ballen\b", r"\baakash\b", r"\bphysics wallah\b", r"\bdon'?t call\b"]),
}


def extract_voice_signals(text: str, call_dur_sec: int = 0) -> Tuple[float, List[str], int]:
    """Compute (voice_score_0_to_1, detected_voice_signals, word_count) from transcript."""
    clean = (text or "").strip()
    words = len(clean.split()) if clean else 0
    low = clean.lower()

    signals: List[str] = []
    score = 0.20 if words >= 10 else 0.05
    if words >= 45:
        score += 0.18
        signals.append("engaged_speech")
    elif words >= 20:
        score += 0.10

    if call_dur_sec >= 240:
        score += 0.18
    elif call_dur_sec >= 90:
        score += 0.10

    for sig, (w, pats) in POSITIVE_VOICE_PATTERNS.items():
        if any(re.search(p, low, re.I) for p in pats):
            signals.append(sig)
            score += w

    for sig, (pen, pats) in NEGATIVE_VOICE_PATTERNS.items():
        if any(re.search(p, low, re.I) for p in pats):
            signals.append(sig)
            score -= pen

    return round(max(0.0, min(1.0, score)), 3), signals, words


def classify_transcript(text: str, call_dur_sec: int = 0) -> Dict[str, Any]:
    """Map an offline call transcript (+ duration) to MCUBE #l1 / #l2 disposition + voice score."""
    voice_score, voice_signals, word_count = extract_voice_signals(text, call_dur_sec)

    if 0 < call_dur_sec < 15:
        return {
            "l1": "Non Contact",
            "l2": "Online School Pitched?",
            "l3": "No",
            "l4": "",
            "confidence": 1.0,
            "voice_score": voice_score,
            "voice_signals": voice_signals,
            "word_count": word_count,
            "reason": f"Short call ({call_dur_sec}s < 15s)",
            "transcript": text.strip(),
        }

    low = (text or "").strip().lower()
    if not low:
        return {
            "l1": "",
            "l2": "",
            "l3": "",
            "l4": "",
            "confidence": 0.0,
            "voice_score": voice_score,
            "voice_signals": voice_signals,
            "word_count": word_count,
            "reason": "No speech detected",
            "transcript": "",
        }

    best: Optional[Dict[str, Any]] = None
    best_hits = 0
    for l1, default_l2, base_conf, patterns, sub_overrides in CLASSIFIER_RULES:
        hits = sum(1 for pat in patterns if re.search(pat, low, re.I))
        if hits > best_hits:
            best_hits = hits
            chosen_l2 = default_l2
            for sub_pat, sub_lbl in sub_overrides:
                if re.search(sub_pat, low, re.I):
                    chosen_l2 = sub_lbl
                    break
            conf = min(0.97, base_conf + 0.04 * (hits - 1))
            best = {
                "l1": l1,
                "l2": chosen_l2,
                "l3": "Online School Pitched?",
                "l4": "No",
                "confidence": round(conf, 2),
                "voice_score": voice_score,
                "voice_signals": voice_signals,
                "word_count": word_count,
                "reason": f"Matched {hits} offline transcript signal(s)",
                "transcript": text.strip()[:400],
            }

    if best:
        return best

    return {
        "l1": "WFC",
        "l2": "Warm Followup",
        "l3": "Online School Pitched?",
        "l4": "No",
        "confidence": 0.55 if word_count < 15 else 0.76,
        "voice_score": voice_score,
        "voice_signals": voice_signals,
        "word_count": word_count,
        "reason": "Active conversation detected (Warm Followup)",
        "transcript": text.strip()[:400],
    }


class LocalLoopbackRecorder:
    """Records Windows WASAPI loopback audio purely in memory (zero disk PII)."""

    def __init__(self) -> None:
        self._recording = False
        self._frames: List[bytes] = []
        self._sample_rate = 16000
        self._channels = 1
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._whisper = None

    def _get_whisper(self):
        if self._whisper is None:
            from faster_whisper import WhisperModel
            self._whisper = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")
        return self._whisper

    def start(self) -> bool:
        with self._lock:
            if self._recording:
                self._frames.clear()
                return True
            self._frames = []
            self._recording = True
            self._thread = threading.Thread(target=self._record_loop, daemon=True)
            self._thread.start()
            return True

    def cancel(self) -> None:
        with self._lock:
            self._recording = False
            self._frames.clear()

    def _record_loop(self) -> None:
        try:
            import pyaudiowpatch as pyaudio
            with pyaudio.PyAudio() as p:
                wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
                default_speakers = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
                if not default_speakers.get("isLoopbackDevice"):
                    for loopback in p.get_loopback_device_info_generator():
                        if default_speakers["name"] in loopback["name"]:
                            default_speakers = loopback
                            break
                self._sample_rate = int(default_speakers["defaultSampleRate"])
                self._channels = int(default_speakers["maxInputChannels"])
                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=self._channels,
                    rate=self._sample_rate,
                    frames_per_buffer=1024,
                    input=True,
                    input_device_index=default_speakers["index"],
                )
                try:
                    while self._recording:
                        data = stream.read(1024, exception_on_overflow=False)
                        self._frames.append(data)
                finally:
                    stream.stop_stream()
                    stream.close()
        except Exception as e:
            print(f"[AudioSidecar] Loopback capture note: {e}")
            self._recording = False

    def stop_and_classify(self, call_dur_sec: int = 0) -> Dict[str, Any]:
        with self._lock:
            self._recording = False
            frames = list(self._frames)
            self._frames.clear()

        if 0 < call_dur_sec < 15:
            return classify_transcript("", call_dur_sec=call_dur_sec)

        if not frames:
            return classify_transcript("", call_dur_sec=call_dur_sec)

        raw_bytes = b"".join(frames)
        # Resample/mono in-memory WAV for faster-whisper
        audio_np = np.frombuffer(raw_bytes, dtype=np.int16)
        if self._channels > 1:
            audio_np = audio_np.reshape(-1, self._channels).mean(axis=1).astype(np.int16)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self._sample_rate)
            wf.writeframes(audio_np.tobytes())
        buf.seek(0)

        try:
            model = self._get_whisper()
            segments, _ = model.transcribe(buf, beam_size=1, vad_filter=True)
            transcript = " ".join(seg.text.strip() for seg in segments if seg.text)
            return classify_transcript(transcript, call_dur_sec=call_dur_sec)
        except Exception as e:
            return {
                "l1": "",
                "l2": "",
                "l3": "",
                "confidence": 0.0,
                "reason": f"Whisper error: {e}",
                "transcript": "",
            }


RECORDER = LocalLoopbackRecorder()


class SidecarHandler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok", "model": WHISPER_MODEL_SIZE})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = {}

        if self.path == "/start":
            RECORDER.start()
            self._send(200, {"started": True})
        elif self.path == "/cancel":
            RECORDER.cancel()
            self._send(200, {"cancelled": True})
        elif self.path == "/stop_and_classify":
            dur = int(data.get("call_dur_sec") or 0)
            res = RECORDER.stop_and_classify(call_dur_sec=dur)
            self._send(200, res)
        elif self.path == "/classify_text":
            res = classify_transcript(str(data.get("text") or ""), int(data.get("call_dur_sec") or 0))
            self._send(200, res)
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        return


def main():
    print(f"[AudioSidecar] Offline Whisper ({WHISPER_MODEL_SIZE}) listening on http://127.0.0.1:{PORT}")
    HTTPServer(("127.0.0.1", PORT), SidecarHandler).serve_forever()


if __name__ == "__main__":
    main()
