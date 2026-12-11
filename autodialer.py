#!/usr/bin/env python3
"""
LeadSquared + MCUBE Auto-Dialer v4 (Final Production)
=====================================================
Target URL: https://in21.leadsquared.com/OpportunityManagement?ec=12000
Dialer URL: https://dialer.mcube.com/index.html

Fully verified on live LeadSquared DOM:
  1. Grid: Locates leads with matching stages and clicks 'a[href*='OpportunityDetails']'
  2. Details: Calls click-to-call via 'a[onclick*='onLeadDetailsNumberClick']'
  3. Confirmation: Clicks 'Yes' on the placement modal to initiate the call
  4. MCUBE Soft Phone: Tracks WebRTC call status in real-time
  5. Return: Executes 'GoBackToSource()' to return to the grid for the next lead
"""

import asyncio
import datetime
import gc
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from typing import Optional

from playwright.async_api import async_playwright, Page, Browser

from lsq_auth import LSQCredentials, load_credentials, save_credentials, prompt_lsq_credentials_dialog
from lsq_client import LeadSquaredClient
from lead_ranker import LeadRanker

try:
    import winsound
except ImportError:
    winsound = None

# ============================================================
# APP DIRECTORY & LOGGING CONFIGURATION
# ============================================================
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    # If running inside macOS .app bundle, point to folder containing the .app
    if sys.platform == "darwin" and ".app/Contents/MacOS" in APP_DIR:
        APP_DIR = os.path.abspath(os.path.join(APP_DIR, "../../.."))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(APP_DIR, "config.json")
STATE_PATH = os.path.join(APP_DIR, "session_state.json")
LOG_PATH = os.path.join(APP_DIR, "autodialer.log")

# Keep log file lightweight on low-spec/low-disk systems (cap at 1 MB)
try:
    if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
        with open(LOG_PATH, "rb") as _lf_r:
            _lf_r.seek(-51200, os.SEEK_END)
            _tail = _lf_r.read()
        with open(LOG_PATH, "wb") as _lf_w:
            _lf_w.write(_tail)
except Exception:
    pass

class _FileLogger:
    def __init__(self, filepath):
        self.filepath = filepath
    def write(self, data):
        try:
            with open(self.filepath, "a", encoding="utf-8", errors="replace") as f:
                f.write(data)
        except Exception:
            pass
    def flush(self):
        pass

if sys.stdout is None:
    sys.stdout = _FileLogger(LOG_PATH)
if sys.stderr is None:
    sys.stderr = _FileLogger(LOG_PATH)

# ============================================================
# CONFIGURATION
# ============================================================
CDP_URL = "http://localhost:9222"
LSQ_MANAGE_URL = "https://in21.leadsquared.com/OpportunityManagement?ec=12000"

START_PAGE = 1
TARGET_STAGES = [
    "Non Contact",
    "Assigned",
    "Open - Assigned",
    "Open Assigned",
    "Open",
    "New",
    "Lead Connected"
]
EXCLUDE_SUB_STAGES = [
    "Open - Demo Done",
    "Demo Done",
    "Deferred Hot",
    "Deffered Hot",
    "Wave Form not filled",
    "Waveform not filled",
    "Wave Form",
    "Waveform",
    "Language Barrier",
    "Language Barier",
    "Invalid Lead",
    "Not Interested",
    "Invalid",
    "User registered by mistake"
]
RING_TIMEOUT = 38         # seconds before marking DNP
DELAY_AFTER_DNP = 2       # seconds pause between calls
DELAY_AFTER_CONNECTED = 2 # seconds after disposition before next call

if os.path.exists(CONFIG_PATH):
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as _f:
            _cfg = json.load(_f)
            START_PAGE = int(_cfg.get("start_page", START_PAGE))
            TARGET_STAGES = _cfg.get("target_stages", TARGET_STAGES)
            EXCLUDE_SUB_STAGES = _cfg.get("exclude_sub_stages", EXCLUDE_SUB_STAGES)
            RING_TIMEOUT = _cfg.get("ring_timeout_seconds", RING_TIMEOUT)
            DELAY_AFTER_DNP = _cfg.get("delay_between_calls", DELAY_AFTER_DNP)
    except Exception:
        pass

# Command line argument override: --page <N>
for _idx, _arg in enumerate(sys.argv):
    if _arg in ("--page", "-p") and _idx + 1 < len(sys.argv):
        try:
            START_PAGE = int(sys.argv[_idx + 1])
        except ValueError:
            pass


def ts():
    return datetime.datetime.now().strftime("%H:%M:%S")

def log(msg, level="INFO"):
    colors = {
        "INFO": "",
        "OK": "\033[92m",
        "WARN": "\033[93m",
        "ERR": "\033[91m",
        "CALL": "\033[96m"
    }
    reset = "\033[0m"
    c = colors.get(level, "")
    line = f"[{ts()}] [{level}] {msg}"
    formatted = f"[{ts()}] {c}[{level}]{reset} {msg}"
    try:
        print(formatted)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as _lf:
            _lf.write(line + "\n")
    except Exception:
        pass

def is_port_open(host="127.0.0.1", port=9222):
    """Check if remote debugging port is open."""
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False

def get_chrome_executable():
    """Locate Google Chrome executable across Windows and macOS."""
    if sys.platform == "win32":
        # 1. Check Windows Registry
        try:
            import winreg
            for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for subkey in (
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe",
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
                ):
                    try:
                        with winreg.OpenKey(root_key, subkey) as k:
                            val, _ = winreg.QueryValueEx(k, "")
                            if val and os.path.isfile(val):
                                return val
                    except OSError:
                        pass
        except Exception:
            pass

        # 2. Check Standard Directory Paths
        candidates = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("ProgramW6432", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
        ]
        for p in candidates:
            if p and os.path.isfile(p):
                return p

        # 3. Check PATH
        for c in ["chrome.exe", "chrome"]:
            f = shutil.which(c)
            if f and os.path.isfile(f):
                return f

    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        ]
        for p in candidates:
            if os.path.isfile(p):
                return p
        for c in ["google-chrome", "chromium"]:
            f = shutil.which(c)
            if f:
                return f
    else:
        for cmd in ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]:
            found = shutil.which(cmd)
            if found:
                return found
    return None

def auto_launch_chrome():
    """Ensure Chrome is running with remote debugging port 9222 and open LS + MCUBE."""
    chrome_bin = get_chrome_executable()

    if sys.platform == "win32":
        base_dir = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        profile_dir = os.path.join(base_dir, "MCUBE_AutoDialer", "chrome-profile")
    else:
        profile_dir = os.path.expanduser("~/chrome-autodial-profile")

    try:
        os.makedirs(profile_dir, exist_ok=True)
    except Exception as e:
        log(f"Profile directory notice: {e}", "WARN")

    if not is_port_open("127.0.0.1", 9222):
        if not chrome_bin:
            log("Google Chrome binary not found! Please install Chrome or launch it manually with port 9222.", "ERR")
            return False

        log("Auto-launching Google Chrome on port 9222 with safe low-spec optimization flags...", "INFO")
        safe_flags = [
            "--remote-debugging-port=9222",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--disable-translate",
            "--metrics-recording-only",
            "--no-pings",
            "--disk-cache-size=52428800",
            "--new-window",
            LSQ_MANAGE_URL,
            "https://dialer.mcube.com/index.html"
        ]
        try:
            if sys.platform == "win32":
                cmd = (
                    f'start "" "{chrome_bin}" '
                    f'--remote-debugging-port=9222 --remote-allow-origins=* '
                    f'--user-data-dir="{profile_dir}" '
                    f'--no-first-run --no-default-browser-check '
                    f'--disable-background-timer-throttling --disable-renderer-backgrounding '
                    f'--disable-sync --disable-translate --metrics-recording-only --no-pings '
                    f'--disk-cache-size=52428800 --new-window '
                    f'"{LSQ_MANAGE_URL}" "https://dialer.mcube.com/index.html"'
                )
                subprocess.Popen(cmd, shell=True)
            else:
                subprocess.Popen([chrome_bin] + safe_flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            log(f"Failed to auto-launch Chrome: {e}", "ERR")
            return False

        # Wait up to 15 seconds for port 9222 to become available
        for _ in range(15):
            time.sleep(1)
            if is_port_open("127.0.0.1", 9222):
                log("Google Chrome is now running and listening on port 9222!", "OK")
                return True

        return False
    else:
        log("Google Chrome is already listening on port 9222.", "OK")
        return True

def play_connected_chime():
    """Cross-platform audible alert when call connects."""
    try:
        if sys.platform == "win32" and winsound:
            winsound.Beep(1000, 300)
            winsound.Beep(1400, 200)
        elif sys.platform == "darwin":
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass


# ============================================================
# FLOATING MINI-CONTROLLER (Tkinter Always-on-Top)
# ============================================================
class MiniController:
    def __init__(self, loop, initial_page=1, strategy_mode="AUTO_ADAPTIVE", on_mode_change=None, on_keys_click=None):
        self.loop = loop
        self.stopped = False
        self.paused = False
        self.retry_connect_requested = False
        self.refresh_ranks_requested = False
        self.customer_answered = asyncio.Event()
        self.skip_lead = asyncio.Event()
        self.disposition_done = asyncio.Event()
        self.resume_event = asyncio.Event()
        self.current_page = initial_page
        self.page_jump_requested = False
        self.requested_page = initial_page
        self.strategy_mode = strategy_mode
        self._on_mode_change = on_mode_change
        self._on_keys_click = on_keys_click
        self.root = None
        self._status_lbl = None
        self._lead_lbl = None
        self._stats_lbl = None
        self._kpi_lbl = None
        self._mode_btn = None
        self._page_entry = None
        self._thread = threading.Thread(target=self._build, daemon=True)
        self._thread.start()
        time.sleep(0.4)

    def _build(self):
        try:
            self.root = tk.Tk()
            self.root.title("Auto-Dialer Control")
            self.root.geometry("345x405+25+25")
            self.root.attributes("-topmost", True)
            self.root.resizable(False, False)
            self.root.configure(bg="#1E1E2E")

            self._status_lbl = tk.Label(
                self.root,
                text="STARTING...",
                font=("Segoe UI", 10, "bold"),
                fg="#F9E2AF",
                bg="#1E1E2E",
                wraplength=325,
                justify="left"
            )
            self._status_lbl.pack(pady=(8, 2), padx=10, anchor="w")

            self._lead_lbl = tk.Label(
                self.root,
                text="Lead: -",
                font=("Segoe UI", 9),
                fg="#89B4FA",
                bg="#1E1E2E"
            )
            self._lead_lbl.pack(padx=10, anchor="w")

            self._stats_lbl = tk.Label(
                self.root,
                text="Dialed: 0 | Connected: 0 | DNP: 0",
                font=("Segoe UI", 8),
                fg="#BAC2DE",
                bg="#1E1E2E"
            )
            self._stats_lbl.pack(padx=10, anchor="w")

            self._kpi_lbl = tk.Label(
                self.root,
                text="Today: 0/250 Dials | 0/150m Talk | Queue: -",
                font=("Segoe UI", 8, "bold"),
                fg="#A6E3A1",
                bg="#1E1E2E"
            )
            self._kpi_lbl.pack(padx=10, anchor="w", pady=(0, 4))

            # Strategy Mode + API Keys Row
            rank_frame = tk.Frame(self.root, bg="#1E1E2E")
            rank_frame.pack(fill=tk.X, padx=10, pady=(0, 5))

            self._mode_btn = tk.Button(
                rank_frame,
                text=self._mode_label(self.strategy_mode),
                font=("Segoe UI", 8, "bold"),
                bg="#313244",
                fg="#F9E2AF",
                cursor="hand2",
                command=self._cycle_strategy_mode,
            )
            self._mode_btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 3))

            tk.Button(
                rank_frame,
                text="🔄 Refresh",
                font=("Segoe UI", 8, "bold"),
                bg="#94E2D5",
                fg="#11111B",
                cursor="hand2",
                command=self._on_refresh_ranks,
            ).pack(side=tk.LEFT, padx=(0, 3))

            tk.Button(
                rank_frame,
                text="🔑 API Keys",
                font=("Segoe UI", 8, "bold"),
                bg="#45475A",
                fg="#CDD6F4",
                cursor="hand2",
                command=self._open_keys_dialog,
            ).pack(side=tk.LEFT)

            # Chrome Connection Action Row (Quick Launch & Reconnect)
            chrome_frame = tk.Frame(self.root, bg="#1E1E2E")
            chrome_frame.pack(fill=tk.X, padx=10, pady=(0, 6))

            tk.Button(chrome_frame, text="🚀 Launch Chrome", font=("Segoe UI", 8, "bold"), bg="#89DCEB", fg="#11111B",
                      cursor="hand2", command=self._on_launch_chrome).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 2))

            tk.Button(chrome_frame, text="🔄 Connect", font=("Segoe UI", 8, "bold"), bg="#FAB387", fg="#11111B",
                      cursor="hand2", command=self._on_retry_connect).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(2, 0))

            # Page Navigation Row (Jump to any page anytime)
            page_frame = tk.Frame(self.root, bg="#1E1E2E")
            page_frame.pack(fill=tk.X, padx=10, pady=(0, 6))

            tk.Label(page_frame, text="Page:", font=("Segoe UI", 9, "bold"), fg="#CDD6F4", bg="#1E1E2E").pack(side=tk.LEFT)

            self._page_entry = tk.Entry(page_frame, width=4, font=("Segoe UI", 9, "bold"), justify="center", bg="#313244", fg="#F5E0DC", insertbackground="white")
            self._page_entry.insert(0, str(self.current_page))
            self._page_entry.pack(side=tk.LEFT, padx=(4, 6))

            tk.Button(page_frame, text="Go", font=("Segoe UI", 8, "bold"), bg="#CBA6F7", fg="#11111B",
                      cursor="hand2", width=4, command=self._on_jump_page).pack(side=tk.LEFT, padx=1)

            tk.Button(page_frame, text="◀ Prev", font=("Segoe UI", 8), bg="#45475A", fg="#CDD6F4",
                      cursor="hand2", command=self._on_prev_page).pack(side=tk.LEFT, padx=2)

            tk.Button(page_frame, text="Next ▶", font=("Segoe UI", 8), bg="#45475A", fg="#CDD6F4",
                      cursor="hand2", command=self._on_next_page).pack(side=tk.LEFT, padx=2)

            tk.Button(
                self.root,
                text="📞 Customer Answered",
                font=("Segoe UI", 10, "bold"),
                bg="#A6E3A1",
                fg="#11111B",
                cursor="hand2",
                command=self._on_customer_answered
            ).pack(fill=tk.X, padx=10, pady=2)

            tk.Button(
                self.root,
                text="💾 Disposition Done (Resume)",
                font=("Segoe UI", 9, "bold"),
                bg="#89B4FA",
                fg="#11111B",
                cursor="hand2",
                command=self._on_disposition_done
            ).pack(fill=tk.X, padx=10, pady=2)

            row = tk.Frame(self.root, bg="#1E1E2E")
            row.pack(fill=tk.X, padx=10, pady=4)

            tk.Button(
                row,
                text="⏭ Skip",
                font=("Segoe UI", 9),
                bg="#F38BA8",
                fg="#11111B",
                cursor="hand2",
                command=lambda: self.loop.call_soon_threadsafe(self.skip_lead.set)
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 2))

            tk.Button(
                row,
                text="⏸ Pause",
                font=("Segoe UI", 9),
                bg="#F9E2AF",
                fg="#11111B",
                cursor="hand2",
                command=self._toggle_pause
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=2)

            tk.Button(
                row,
                text="🛑 Stop",
                font=("Segoe UI", 9),
                bg="#585B70",
                fg="#CDD6F4",
                cursor="hand2",
                command=self._stop
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(2, 0))

            self.root.protocol("WM_DELETE_WINDOW", self._stop)
            self.root.mainloop()
        except Exception as e:
            print(f"[GUI] Controller Error: {e}")

    def _on_customer_answered(self):
        self.status("📞 CUSTOMER ANSWERED (AUTO-PAUSED)")
        self.paused = True
        self.loop.call_soon_threadsafe(self.customer_answered.set)

    def _on_disposition_done(self):
        self.paused = False
        self.status("▶ RESUMING DIALER...")
        self.loop.call_soon_threadsafe(self.disposition_done.set)
        self.loop.call_soon_threadsafe(self.resume_event.set)

    def _on_launch_chrome(self):
        self.status("🚀 Launching Google Chrome...")
        threading.Thread(target=auto_launch_chrome, daemon=True).start()

    def _on_retry_connect(self):
        self.status("🔄 Connecting to Chrome on port 9222...")
        self.retry_connect_requested = True

    def _on_refresh_ranks(self):
        self.status("🧠 Refreshing rankings...")
        self.refresh_ranks_requested = True

    def _on_jump_page(self):
        try:
            val = int(self._page_entry.get().strip())
            if val >= 1:
                self.requested_page = val
                self.page_jump_requested = True
        except ValueError:
            pass

    def _on_prev_page(self):
        try:
            val = int(self._page_entry.get().strip())
            if val > 1:
                self.requested_page = val - 1
                self.page_jump_requested = True
                self.set_page_display(self.requested_page)
        except ValueError:
            pass

    def _on_next_page(self):
        try:
            val = int(self._page_entry.get().strip())
            self.requested_page = val + 1
            self.page_jump_requested = True
            self.set_page_display(self.requested_page)
        except ValueError:
            pass

    def set_page_display(self, page_num):
        self.current_page = page_num
        if self.root and self._page_entry:
            try:
                self.root.after(0, lambda: self._update_entry(page_num))
            except Exception:
                pass

    def _update_entry(self, page_num):
        try:
            if self._page_entry:
                self._page_entry.delete(0, tk.END)
                self._page_entry.insert(0, str(page_num))
        except Exception:
            pass

    def _toggle_pause(self):
        self.paused = not self.paused
        if not self.paused:
            self.status("▶ RESUMED")
            self.loop.call_soon_threadsafe(self.resume_event.set)
            self.loop.call_soon_threadsafe(self.disposition_done.set)
        else:
            self.status("⏸️ PAUSED")
        if not self.paused:
            self.loop.call_soon_threadsafe(self.resume_event.set)

    def _stop(self):
        self.stopped = True
        self.loop.call_soon_threadsafe(self.skip_lead.set)
        try:
            if self.root:
                self.root.after(0, self.root.quit)
        except Exception:
            pass

    def status(self, text):
        if self.root and self._status_lbl:
            try:
                self.root.after(0, lambda: self._safe_config_label(self._status_lbl, text))
            except Exception:
                pass

    def _safe_config_label(self, lbl, text):
        try:
            lbl.config(text=text)
        except Exception:
            pass

    def lead(self, name):
        if self.root and self._lead_lbl:
            try:
                self.root.after(0, lambda: self._safe_config_label(self._lead_lbl, f"Lead: {name[:30]}"))
            except Exception:
                pass

    def stats(self, dialed, connected, dnp):
        if self.root and self._stats_lbl:
            try:
                txt = f"Dialed: {dialed} | Connected: {connected} | DNP: {dnp}"
                self.root.after(0, lambda: self._safe_config_label(self._stats_lbl, txt))
            except Exception:
                pass

    @staticmethod
    def _mode_label(mode: str) -> str:
        if mode == "TALK_4M":
            return "🗣️ Mode: Max 4m+ Talktime"
        if mode == "DIALS_250":
            return "🚀 Mode: 250+ Dials Velocity"
        if mode == "FRESH_ASSIGNED":
            return "✨ Mode: Fresh Untouched Assigned"
        return "🤖 Mode: Auto-Adaptive (4m+ / 250)"

    def _cycle_strategy_mode(self):
        order = ["AUTO_ADAPTIVE", "TALK_4M", "DIALS_250", "FRESH_ASSIGNED"]
        idx = order.index(self.strategy_mode) if self.strategy_mode in order else 0
        self.strategy_mode = order[(idx + 1) % len(order)]
        if self._mode_btn:
            try:
                self._mode_btn.config(text=self._mode_label(self.strategy_mode))
            except Exception:
                pass
        if self._on_mode_change:
            self._on_mode_change(self.strategy_mode)

    def _open_keys_dialog(self):
        if self._on_keys_click:
            threading.Thread(target=self._on_keys_click, daemon=True).start()

    def update_kpi(self, dials_today: int, talk_sec_today: int, queue_len: int, eff_mode: str = ""):
        if self.root and self._kpi_lbl:
            try:
                talk_mins = talk_sec_today // 60
                tag = " [250+ CatchUp]" if eff_mode == "DIALS_250" and self.strategy_mode == "AUTO_ADAPTIVE" else ""
                txt = f"Today: {dials_today}/250 Dials | {talk_mins}/150m Talk | Q: {queue_len}{tag}"
                self.root.after(0, lambda: self._safe_config_label(self._kpi_lbl, txt))
            except Exception:
                pass


# ============================================================
# MAIN AUTO-DIALER
# ============================================================
class AutoDialer:
    def __init__(self):
        self.browser: Optional[Browser] = None
        self.lsq: Optional[Page] = None
        self.mcube: Optional[Page] = None
        self.mcube_portal: Optional[Page] = None
        self.mcube_pages: list[Page] = []
        self.ctrl: Optional[MiniController] = None
        self.pw = None
        self.dialed = 0
        self.connected = 0
        self.dnp = 0
        self.processed = set()
        self.current_phone = ""
        self._call_answer_ts = 0.0
        self._allow_short_auto_disp = False
        self._last_ai_disp = ""
        self._last_ai_note = ""
        self._last_voice_score = -1.0
        self._last_voice_signals: list[str] = []
        self.creds: LSQCredentials = load_credentials()
        self.lsq_client: Optional[LeadSquaredClient] = LeadSquaredClient(self.creds) if self.creds.is_configured() else None
        self.ranker: LeadRanker = LeadRanker(self.lsq_client)
        self._keys_update_requested = False

    def _handle_mode_change(self, new_mode: str):
        self.creds.strategy_mode = new_mode
        save_credentials(self.creds)
        if self.ctrl:
            self.ctrl.refresh_ranks_requested = True
        log(f"Strategy mode switched to: {new_mode}", "INFO")

    def _handle_keys_click(self):
        self._keys_update_requested = True

    async def _handle_manual_rank_refresh(self, eff_mode: str):
        """Force an immediate Top-50 ranking refresh when requested by the user."""
        self.ctrl.refresh_ranks_requested = False
        if not (self.lsq_client and self.creds.is_configured()):
            log("Manual ranking refresh skipped: LeadSquared API keys not configured.", "WARN")
            self.ctrl.status("⚠️ SET API KEYS TO RANK")
            return
        self.ctrl.status("🧠 MANUAL RANKING REFRESH...")
        log("Manual ranking refresh requested by user...", "INFO")
        self.ranker.last_refresh_ts = 0.0
        self.ranker.dialed_in_cycle.clear()
        try:
            cnt = await self.ranker.refresh_top_50(
                configured_mode=self.creds.strategy_mode,
                extra_excludes=EXCLUDE_SUB_STAGES,
                log_fn=log,
                status_fn=self.ctrl.status,
            )
            log(f"Manual ranking refresh complete: {cnt} leads queued.", "OK")
        except Exception as re_err:
            log(f"Manual ranking refresh error: {re_err}", "WARN")
        q_len = len(self.ranker.top_queue) + len(self.ranker.overflow_queue)
        self.ctrl.update_kpi(self.ranker.stats.dials, self.ranker.stats.talktime_sec, q_len, eff_mode)

    async def open_ranked_lead(self, item: dict) -> str:
        """
        Resolve the relevant OpportunityId for a Top-50 ranked Lead and navigate directly
        to OpportunityDetails?opportunityId=<ID>&opportunityEvent=12000.
        Returns: "OK", "SKIP" (excluded/no active opp), or "ERR".
        """
        pid = item.get("prospect_id", "")
        name = item.get("name", "Lead")
        score = item.get("score", 0)
        p4 = int(round(item.get("p_talk_4m", 0) * 100))
        reasons = ", ".join(item.get("reasons") or [])

        opp_info = await self.ranker.resolve_relevant_opportunity(pid, extra_excludes=EXCLUDE_SUB_STAGES)
        if opp_info and opp_info.get("excluded"):
            log(f"🚫 SKIPPING TOP-50 LEAD ({name}): All opportunities are excluded/closed", "WARN")
            self.ctrl.status(f"🚫 SKIPPED ({name[:18]})")
            return "SKIP"

        opp_id = opp_info.get("opportunity_id") if opp_info else None
        opp_stage = opp_info.get("status", "") if opp_info else item.get("stage", "")

        log(f"Opening Top-50 Opportunity: {name} ({opp_stage}) | Score={score} | P(4m+)={p4}% ({reasons})", "CALL")
        self.ctrl.lead(f"{name} ({score:.0f}% | 4m+:{p4}%)")
        self.ctrl.status("📂 OPENING OPPORTUNITY...")

        try:
            await self.dismiss_alerts()
            if opp_id:
                url = f"https://in21.leadsquared.com/OpportunityManagement/OpportunityDetails?opportunityId={opp_id}&opportunityEvent=12000"
            else:
                url = f"https://in21.leadsquared.com/LeadManagement/LeadDetails?LeadID={pid}"
            await self.lsq.goto(url, wait_until="domcontentloaded", timeout=15000)
            if await self._is_lsq_login_page():
                log("LeadSquared redirected to login — pausing before dialing.", "WARN")
                self.ctrl.status("🔑 LOG IN TO LEADSQUARED (NO CALLS)")
                return "ERR"
            try:
                await self.lsq.wait_for_selector("a[onclick*='onLeadDetailsNumberClick'], a:has-text('+91')", timeout=6000)
            except Exception:
                await asyncio.sleep(0.6)
            return "OK"
        except Exception as e:
            log(f"Error opening Top-50 opportunity {pid}: {e}", "ERR")
            return "ERR"

    async def connect(self):
        """Connect to Chrome via CDP and find active pages with resilient auto-retry."""
        while not self.ctrl.stopped:
            if not is_port_open("127.0.0.1", 9222):
                self.ctrl.status("⚠️ WAITING FOR CHROME (PORT 9222)...")
                log("Chrome is not listening on port 9222. Auto-launching Google Chrome...", "INFO")
                # Run auto_launch_chrome in background executor so Tkinter UI does not freeze
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, auto_launch_chrome)

            if is_port_open("127.0.0.1", 9222):
                self.ctrl.status("🔄 CONNECTING TO CHROME CDP...")
                try:
                    if not self.pw:
                        self.pw = await async_playwright().start()
                    self.browser = await self.pw.chromium.connect_over_cdp(CDP_URL)
                    log("Connected to Google Chrome successfully!", "OK")
                    self.ctrl.status("🔍 SEARCHING TABS...")
                    await self.find_pages()
                    return True
                except Exception as e:
                    log(f"CDP connection attempt error: {e}", "WARN")
                    self.ctrl.status("⚠️ RETRYING CHROME CDP CONNECTION...")
            else:
                self.ctrl.status("⚠️ CHROME NOT DETECTED: CLICK '🚀 LAUNCH CHROME'")

            # Wait before re-checking, or wake immediately if user clicked retry
            for _ in range(6):
                if self.ctrl.stopped:
                    return False
                if self.ctrl.retry_connect_requested:
                    self.ctrl.retry_connect_requested = False
                    break
                await asyncio.sleep(0.5)

        return False

    async def ensure_connected(self):
        """
        Sleep/Wake & Crash Protection:
        Verify Chrome CDP connection is alive; if laptop slept or Chrome dropped CDP,
        wait for network/Chrome recovery and seamlessly reconnect without crashing.
        """
        if self.ctrl.stopped:
            return False

        needs_reconnect = False
        try:
            if not self.browser or not self.browser.is_connected():
                needs_reconnect = True
            elif not self.lsq or self.lsq.is_closed():
                await self.find_pages()
                if not self.lsq or self.lsq.is_closed():
                    needs_reconnect = True
        except Exception:
            needs_reconnect = True

        if needs_reconnect:
            log("⚠️ Browser CDP disconnected (laptop sleep/wake or closed tab). Reconnecting...", "WARN")
            self.ctrl.status("🔄 RECONNECTING AFTER SLEEP...")
            self.browser = None
            self.lsq = None
            self.mcube = None
            self.mcube_portal = None
            self.mcube_pages = []
            await asyncio.sleep(1.5)
            return await self.connect()

        return True

    async def find_pages(self):
        """Dynamically detect or refresh LeadSquared and MCUBE pages."""
        self.lsq = None
        self.mcube = None
        self.mcube_portal = None
        self.mcube_pages = []

        if not self.browser or not self.browser.contexts:
            return

        # Prioritize exact Manage Opportunities tab and MCUBE Soft Phone
        for ctx in self.browser.contexts:
            for p in ctx.pages:
                if p.is_closed():
                    continue
                url = p.url.lower()

                # Track ALL MCUBE pages (both Soft Phone and Portal / Dashboard)
                if "mcube" in url:
                    self.mcube_pages.append(p)
                    if "dialer.mcube.com" in url and not self.mcube:
                        self.mcube = p
                        log(f"Found MCUBE Phone tab: {p.url[:60]}", "OK")
                    if "vedantu.mcube.com" in url and not self.mcube_portal:
                        self.mcube_portal = p
                        log(f"Found MCUBE Portal tab: {p.url[:60]}", "OK")

                # LeadSquared Manage Grid or Identity login
                if "opportunitymanagement?ec=12000" in url and not self.lsq:
                    self.lsq = p
                    log(f"Found LeadSquared Grid: {p.url[:60]}", "OK")

        # Fallback for LeadSquared if exact grid URL not found yet
        if not self.lsq:
            for ctx in self.browser.contexts:
                for p in ctx.pages:
                    if p.is_closed():
                        continue
                    url = p.url.lower()
                    if ("opportunitymanagement" in url or "leadsquared.com" in url) and "error" not in url:
                        self.lsq = p
                        log(f"Found LeadSquared page: {p.url[:60]}", "OK")
                        break

        # Fallback: create LeadSquared page if completely absent
        ctx = self.browser.contexts[0]
        if not self.lsq:
            log(f"Opening LeadSquared tab: {LSQ_MANAGE_URL}", "INFO")
            self.lsq = await ctx.new_page()
            await self.lsq.goto(LSQ_MANAGE_URL)

        # Ensure MCUBE Browser Phone (dialer.mcube.com) is always open
        if not self.mcube:
            log("Opening MCUBE Browser Phone tab: https://dialer.mcube.com/index.html", "INFO")
            self.mcube = await ctx.new_page()
            await self.mcube.goto("https://dialer.mcube.com/index.html")
            self.mcube_pages.append(self.mcube)

        # Attach auto-dialog accepter for native alerts/confirms
        if self.lsq:
            try:
                self.lsq.on("dialog", lambda dialog: asyncio.create_task(dialog.accept()))
            except Exception:
                pass

    async def _is_lsq_login_page(self) -> bool:
        """Return True if self.lsq is absent, closed, on a login URL, or showing a login form."""
        if not self.lsq or self.lsq.is_closed():
            return True
        url = (self.lsq.url or "").lower()
        if (
            not url
            or "about:blank" in url
            or "identity.leadsquared.com" in url
            or "/login" in url
            or "/signin" in url
            or "account/login" in url
            or "leadsquared.com" not in url
        ):
            return True
        try:
            return bool(
                await self.lsq.evaluate("""() => {
                    const pwd = document.querySelector('input[type="password"]:not([disabled])');
                    if (pwd && pwd.offsetParent !== null) return true;
                    const t = (document.title || '').toLowerCase();
                    if (t.includes('sign in') || t.includes('log in') || t.includes('login')) return true;
                    const bodyTxt = (document.body ? document.body.innerText : '').slice(0, 800).toLowerCase();
                    return bodyTxt.includes('sign in to your account') || bodyTxt.includes('forgot password');
                }""")
            )
        except Exception:
            return True

    async def ensure_lsq_logged_in(self) -> bool:
        """Block dialing until LeadSquared is logged in."""
        await self.find_pages()
        warned = False
        while not self.ctrl.stopped:
            if self.ctrl.paused:
                return False
            if not await self._is_lsq_login_page():
                return True
            self.ctrl.status("🔑 LOG IN TO LEADSQUARED (NO CALLS)")
            if not warned:
                log("LeadSquared not logged in — no calls will be dialed until login completes.", "WARN")
                warned = True
            await asyncio.sleep(2)
            await self.find_pages()
        return False

    async def ensure_on_grid(self):
        """Ensure self.lsq is logged in and on the Opportunity Management grid."""
        await self.ensure_lsq_logged_in()

        # Check if MCUBE requires login
        while not self.ctrl.stopped and self.mcube and not self.mcube.is_closed():
            try:
                m_body = (await self.mcube.inner_text("body")).lower()
                if "login" in m_body or "sign in" in m_body:
                    self.ctrl.status("🔑 PLEASE LOG IN TO MCUBE")
                    log("MCUBE login required. Please enter credentials in MCUBE Soft Phone...", "WARN")
                    await asyncio.sleep(2)
                    continue
            except Exception:
                pass
            break

        url = self.lsq.url.lower() if self.lsq else ""

        # If currently on OpportunityDetails, use LeadSquared's native GoBackToSource()
        if "opportunitydetails" in url:
            log("On Details page. Returning to grid via GoBackToSource()...", "INFO")
            try:
                await self.lsq.evaluate("GoBackToSource()")
                await asyncio.sleep(2)
            except Exception:
                await self.lsq.goto(LSQ_MANAGE_URL)

        elif "opportunitymanagement" not in url:
            log(f"Navigating to grid ({LSQ_MANAGE_URL})...", "INFO")
            await self.lsq.goto(LSQ_MANAGE_URL, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)

        # Wait for table rows to be present
        try:
            await self.lsq.wait_for_selector("table tbody tr", timeout=15000)
            await asyncio.sleep(1)
        except Exception:
            log("Waiting for grid rows to appear...", "WARN")

    async def get_matching_rows(self):
        """
        Find all table rows matching target stages in a single fast JS evaluation
        (low-spec optimized: avoids 150+ CDP round-trips per page scan).
        """
        try:
            self.ranker._prune_recent_calls()
            cooldown_nums = list(self.ranker.recent_phones.keys())
            raw_leads = await self.lsq.evaluate("""([targetStages, excludeStages, processedKeys, cooldownNums]) => {
                const results = [];
                const processedSet = new Set(processedKeys);
                const rows = document.querySelectorAll('table tbody tr');
                const excLower = excludeStages.map(s => s.toLowerCase());
                const tgtLower = targetStages.map(s => ({ orig: s, low: s.toLowerCase() }));

                for (const row of rows) {
                    const text = (row.innerText || '');
                    const lowText = text.toLowerCase();

                    if (excLower.some(exc => lowText.includes(exc))) continue;

                    if (cooldownNums.length > 0) {
                        const rowDigits = text.replace(/\\D/g, '');
                        if (rowDigits.length >= 10 && cooldownNums.some(num => rowDigits.includes(num))) {
                            continue;
                        }
                    }

                    let matchedStage = null;
                    for (const t of tgtLower) {
                        if (lowText.includes(t.low)) {
                            matchedStage = t.orig;
                            break;
                        }
                    }
                    if (!matchedStage) continue;

                    const oppLink = row.querySelector("a[href*='OpportunityDetails'], a[href*='opportunityId']");
                    if (!oppLink) continue;

                    const linkText = (oppLink.innerText || '').trim();
                    const href = oppLink.getAttribute('href') || '';
                    if (!linkText || linkText.startsWith('+91') || linkText.toLowerCase().includes('[no name]')) continue;

                    const key = `${linkText}_${href}`;
                    if (!processedSet.has(key)) {
                        results.push({ name: linkText, stage: matchedStage, key: key, href: href });
                    }
                }
                return results;
            }""", [TARGET_STAGES, EXCLUDE_SUB_STAGES, list(self.processed), cooldown_nums])
            return raw_leads or []
        except Exception:
            return []

    async def click_opportunity(self, lead):
        """Click the Opportunity Name link to open Opportunity Details."""
        log(f"Opening Opportunity: {lead['name']} ({lead['stage']})", "CALL")
        self.ctrl.lead(f"{lead['name']} ({lead['stage']})")
        self.ctrl.status("📂 OPENING OPPORTUNITY...")

        try:
            clicked = False
            if lead.get("href"):
                loc = self.lsq.locator(f"table tbody tr a[href='{lead['href']}']").first
                if await loc.count() > 0:
                    await loc.click(timeout=3000)
                    clicked = True

            if not clicked:
                loc = self.lsq.locator("table tbody tr a[href*='OpportunityDetails']", has_text=lead["name"]).first
                await loc.click(timeout=5000)

            await asyncio.sleep(1.0)
            await self.lsq.wait_for_load_state("domcontentloaded", timeout=15000)
            await asyncio.sleep(0.5)
            return True
        except Exception as e:
            log(f"Error opening opportunity: {e}", "ERR")
            return False

    async def get_lead_sub_stages(self) -> dict:
        """
        Extract Stage, Sub Stage, and Super Sub Stage from the Opportunity Details page.
        """
        try:
            try:
                await self.lsq.wait_for_selector(".opportunity-status-data, .activity-view-control, [data-schema-name='mx_Custom_4']", timeout=4000)
            except Exception:
                pass
            return await self.lsq.evaluate("""() => {
                let stage = '';
                let subStage = '';
                let superSubStage = '';

                // 0. Direct LeadSquared Opportunity Details DOM selectors
                const oppStatus = document.querySelector('.opportunity-status-data, [data-schema-name="Status"]');
                if (oppStatus) stage = oppStatus.innerText.trim();

                const subEl = document.querySelector('[data-schema-name="mx_Custom_4"]');
                if (subEl) subStage = subEl.innerText.trim();

                const superSubEl = document.querySelector('[data-schema-name="mx_Custom_12"]');
                if (superSubEl) superSubStage = superSubEl.innerText.trim();

                // 0b. LeadSquared .row-fluid.activity-view-edit label -> control pairs
                const editRows = Array.from(document.querySelectorAll('.row-fluid.activity-view-edit, .activity-view-edit'));
                for (const row of editRows) {
                    const lblEl = row.querySelector('.activity-view-label, label');
                    const valEl = row.querySelector('.activity-view-control');
                    if (lblEl && valEl) {
                        const lbl = lblEl.innerText.trim();
                        const val = valEl.innerText.trim();
                        if (/^(Opportunity\\s*)?Stage$/i.test(lbl) && !stage) stage = val;
                        else if (/^Sub\\s*Stage$/i.test(lbl) && !subStage) subStage = val;
                        else if (/^Super\\s*Sub\\s*Stage$/i.test(lbl) && !superSubStage) superSubStage = val;
                    }
                }

                // Early return if all 3 fields were extracted via fast selectors (avoids heavy DOM reflows)
                if (stage && subStage && superSubStage) {
                    return { stage: stage, sub_stage: subStage, super_sub_stage: superSubStage };
                }

                // 1. Look for table rows where first cell matches Stage, Sub Stage or Super Sub Stage
                const trs = Array.from(document.querySelectorAll('tr'));
                for (const tr of trs) {
                    const cells = Array.from(tr.querySelectorAll('td, th'));
                    if (cells.length >= 2) {
                        const lbl = cells[0].innerText.trim();
                        if (/^(Opportunity\\s*)?Stage$/i.test(lbl) && !stage) {
                            stage = cells[1].innerText.trim();
                        } else if (/^Sub\\s*Stage$/i.test(lbl) && !subStage) {
                            subStage = cells[1].innerText.trim();
                        } else if (/^Super\\s*Sub\\s*Stage$/i.test(lbl) && !superSubStage) {
                            superSubStage = cells[1].innerText.trim();
                        }
                    }
                }

                // 2. Look for dt/dd or label/value pairs (lightweight selector: skips generic div/span)
                if (!subStage || !superSubStage || !stage) {
                    const labels = Array.from(document.querySelectorAll('label, dt, .activity-view-label, .field-label'));
                    for (const l of labels) {
                        const txt = l.innerText.trim();
                        if (/^(Opportunity\\s*)?Stage$/i.test(txt) && !stage) {
                            const next = l.nextElementSibling;
                            if (next) stage = next.innerText.trim();
                        }
                        if (/^Sub\\s*Stage$/i.test(txt) && !subStage) {
                            const next = l.nextElementSibling;
                            if (next) subStage = next.innerText.trim();
                        }
                        if (/^Super\\s*Sub\\s*Stage$/i.test(txt) && !superSubStage) {
                            const next = l.nextElementSibling;
                            if (next) superSubStage = next.innerText.trim();
                        }
                    }
                }

                // 3. Fallback: Parse body lines
                if (!subStage || !superSubStage || !stage) {
                    const lines = (document.body.innerText || '').split('\\n');
                    for (let i = 0; i < lines.length; i++) {
                        const line = lines[i].trim();
                        if (/^(Opportunity\\s*)?Stage$/i.test(line) && i + 1 < lines.length && !stage) {
                            stage = lines[i + 1].trim();
                        }
                        if (/^Sub\\s*Stage$/i.test(line) && i + 1 < lines.length && !subStage) {
                            subStage = lines[i + 1].trim();
                        }
                        if (/^Super\\s*Sub\\s*Stage$/i.test(line) && i + 1 < lines.length && !superSubStage) {
                            superSubStage = lines[i + 1].trim();
                        }
                    }
                }

                return { stage: stage, sub_stage: subStage, super_sub_stage: superSubStage };
            }""")
        except Exception:
            return {"stage": "", "sub_stage": "", "super_sub_stage": ""}

    async def confirm_yes(self):
        """
        Wait for the LeadSquared confirmation dialog to appear and click 'Yes'.
        Uses multiple locator strategies with force-click and direct JavaScript evaluation.
        """
        log("Waiting for 'Yes' confirmation dialog...", "INFO")
        self.ctrl.status("👉 CLICKING 'YES'...")

        yes_selectors = [
            "button:has-text('Yes')",
            "a:has-text('Yes')",
            "input[value='Yes']",
            "button:has-text('YES')",
            "a:has-text('YES')",
            ".modal-footer button:has-text('Yes')",
            ".modal-footer a:has-text('Yes')",
            ".modal button:has-text('Yes')",
            ".modal a:has-text('Yes')",
            ".modal-dialog button:has-text('Yes')",
            ".modal-dialog a:has-text('Yes')",
            "button[data-bb-handler='confirm']",
            "button[data-bb-handler='main']",
            ".bootbox button:has-text('Yes')",
            ".ui-dialog-buttonset button:has-text('Yes')",
            ".modal.in .btn-primary",
            ".modal.show .btn-primary",
            ".modal-dialog .btn-primary",
            ".modal-footer .btn-primary"
        ]

        start_wait = time.time()
        while time.time() - start_wait < 6.0:
            # 1. Try JavaScript evaluation first (instant, bypasses animation / overlays)
            try:
                js_clicked = await self.lsq.evaluate("""() => {
                    const elements = Array.from(document.querySelectorAll('button, a, input[type="button"], input[type="submit"]'));
                    for (const el of elements) {
                        const txt = (el.innerText || el.value || '').trim();
                        if (/^yes\\b/i.test(txt) && el.offsetParent !== null) {
                            el.click();
                            return txt;
                        }
                    }
                    return null;
                }""")
                if js_clicked:
                    log(f"Successfully clicked '{js_clicked}' via JavaScript evaluation!", "OK")
                    await asyncio.sleep(1)
                    return True
            except Exception:
                pass

            # 2. Try Playwright locators on main page
            for sel in yes_selectors:
                try:
                    btn = self.lsq.locator(sel).first
                    if await btn.is_visible(timeout=200):
                        txt = (await btn.inner_text()).strip()
                        if "no" in txt.lower() or "cancel" in txt.lower():
                            continue
                        try:
                            await btn.click(timeout=1000)
                        except Exception:
                            await btn.click(force=True, timeout=1000)
                        log(f"Successfully clicked '{txt}' confirmation button via '{sel}'!", "OK")
                        await asyncio.sleep(1)
                        return True
                except Exception:
                    continue

            # 3. Check inside any iframes
            for frame in self.lsq.frames:
                if frame == self.lsq.main_frame:
                    continue
                try:
                    frame_clicked = await frame.evaluate("""() => {
                        const elements = Array.from(document.querySelectorAll('button, a, input[type="button"], input[type="submit"]'));
                        for (const el of elements) {
                            const txt = (el.innerText || el.value || '').trim();
                            if (/^yes\\b/i.test(txt) && el.offsetParent !== null) {
                                el.click();
                                return txt;
                            }
                        }
                        return null;
                    }""")
                    if frame_clicked:
                        log(f"Successfully clicked '{frame_clicked}' in iframe!", "OK")
                        await asyncio.sleep(1)
                        return True
                except Exception:
                    pass

            await asyncio.sleep(0.2)

        log("Notice: 'Yes' confirmation button was not detected within 6s", "WARN")
        return False

    async def dismiss_alerts(self):
        """Auto-dismiss any notification or alert dialogs that appear after Yes."""
        try:
            await self.lsq.evaluate("""() => {
                const buttons = Array.from(document.querySelectorAll('button, a, input[type="button"]'));
                for (const b of buttons) {
                    const txt = (b.innerText || b.value || '').trim();
                    if (/^(ok|okay|close|dismiss)\\b/i.test(txt) && b.offsetParent !== null) {
                        b.click();
                        return;
                    }
                }
            }""")
        except Exception:
            pass

    async def find_and_click_phone(self):
        """
        On Opportunity Details:
        Locate and click the EXACT click-to-call link:
        'a[onclick*='onLeadDetailsNumberClick']'
        Then automatically clicks 'Yes' to initiate the call.
        """
        self.ctrl.status("📱 CLICKING PHONE NUMBER...")
        try:
            await self.lsq.wait_for_selector("a[onclick*='onLeadDetailsNumberClick'], a:has-text('+91')", timeout=5000)
        except Exception:
            await asyncio.sleep(0.6)

        # LeadSquared click-to-call link uses onLeadDetailsNumberClick()
        phone_link = self.lsq.locator("a[onclick*='onLeadDetailsNumberClick']").first

        cnt = await phone_link.count()
        if cnt == 0:
            # Fallback: find any link with '+91' that is NOT LeadDetails
            phone_link = self.lsq.locator("a:has-text('+91'):not([href*='LeadDetails'])").first
            cnt = await phone_link.count()

        if cnt == 0:
            log("No click-to-call phone link found on Details page", "WARN")
            return False

        phone_text = (await phone_link.inner_text()).strip()
        self.current_phone = phone_text

        # Enforce strict 2-hour cooldown per 10-digit phone number
        rem_mins = self.ranker.is_phone_in_cooldown(phone_text)
        if rem_mins > 0:
            log(f"⏳ 2HR COOLDOWN SKIP: {phone_text} already dialed recently ({rem_mins}m left)", "WARN")
            self.ctrl.status(f"⏳ COOLDOWN ({rem_mins}m left)")
            return "COOLDOWN"

        log(f"Found Click-to-Call Phone: {phone_text}", "OK")

        await phone_link.scroll_into_view_if_needed()
        await asyncio.sleep(0.5)
        await phone_link.click()
        log("Clicked phone link! Waiting to click 'Yes'...", "INFO")

        # Explicitly confirm call by clicking 'Yes'
        await self.confirm_yes()

        # Record number in 2-hour persistent cooldown
        self.ranker.mark_phone_dialed(phone_text)

        # Dismiss any subsequent alert dialog
        await asyncio.sleep(0.5)
        await self.dismiss_alerts()

        return "OK"

    async def check_call_status(self) -> Optional[str]:
        """
        Consolidated check across MCUBE Landing Page, Asterisk Confbridge, and Call Log Row 0.
        Returns:
            "ANSWER"       -> Customer answered / connected (auto-pause)
            "BUSY"         -> MCUBE confirmed DNP / Busy / Failed / Hangup without answer
            "PORTAL_CALL"  -> MCUBE Landing Page shows active 'Calling' (Hardphone/Softphone Leg-A accepted)
            None           -> Waiting / idle
        """
        if self.ctrl and self.ctrl.customer_answered.is_set():
            log("Customer answer confirmed via Controller button!", "OK")
            return "ANSWER"

        phone_tail = re.sub(r'\D', '', self.current_phone)[-4:] if self.current_phone else ""

        # 1. Single consolidated evaluate() on vedantu.mcube.com (Disposition Form + .call-notification + Row 0)
        for p in self.mcube_pages:
            if p.is_closed() or "vedantu.mcube.com" not in p.url.lower():
                continue
            try:
                portal_state = await p.evaluate("""(phoneTail) => {
                    try {
                        // A. Check MCUBE Disposition Form popup FIRST (.cdk-overlay-pane / .dialerclass)
                        let overlay = document.querySelector('.cdk-overlay-pane, .dialerclass, .disposition-width');
                        if (overlay && overlay.offsetParent !== null) {
                            let text = (overlay.innerText || '').toUpperCase();
                            if (text.includes('DISPOSITION FORM') || (text.includes('DISPOSITION') && (text.includes('REMARK') || text.includes('SUBMIT') || text.includes('SAVE')))) {
                                // Only treat as DNP/BUSY if the status badge explicitly says DNP/BUSY/NO ANSWER/FAILED/CANCEL
                                // Note: 'HANGUP' on a Disposition Form means a connected call just ended and needs disposition!
                                let badge = overlay.querySelector('.call-sec span, .badge, .status');
                                let badgeText = badge ? (badge.innerText || '').toUpperCase() : '';
                                if (badgeText.includes('DNP') || badgeText.includes('BUSY') || badgeText.includes('NO ANSWER') || badgeText.includes('FAILED') || badgeText.includes('CANCEL')) {
                                    return 'BUSY';
                                }
                                return 'DISPOSITION_OPEN';
                            }
                        }

                        // B. Check visible .call-notification widget only (ignore hidden stale ones)
                        let notif = [...document.querySelectorAll('.call-notification')].find(n => n.offsetParent !== null);
                        if (notif) {
                            let text = (notif.innerText || '').toUpperCase();
                            if (text.includes('ON CALL') || text.includes('ANSWER')) {
                                return 'ANSWER';
                            }
                            if (text.includes('DNP') || text.includes('BUSY') || text.includes('FAILED') ||
                                text.includes('NO ANSWER') || text.includes('CANCEL') || text.includes('AGENT BUSY')) {
                                return 'BUSY';
                            }
                            if (text.includes('HANGUP')) {
                                return 'HANGUP';
                            }
                            if (text.includes('CALLING')) {
                                return 'PORTAL_CALL';
                            }
                        }

                        // C. Check Call Log Row 0 if phoneTail is known
                        if (phoneTail) {
                            let row = document.querySelector('table tbody tr');
                            if (row) {
                                let cells = row.querySelectorAll('td');
                                if (cells.length >= 8) {
                                    let cust = cells[1].innerText || '';
                                    let st = (cells[7].innerText || '').toUpperCase().trim();
                                    if (cust.includes(phoneTail)) {
                                        if (st === 'ANSWER' || st === 'ANSWERED') return 'ANSWER';
                                        if (st.includes('BUSY') || st === 'NO ANSWER' || st === 'DNP' || st === 'CANCEL') return 'BUSY';
                                    }
                                }
                            }
                        }
                    } catch(e) {}
                    return null;
                }""", phone_tail)
                if portal_state == "DISPOSITION_OPEN":
                    log(f"MCUBE Disposition Form arrived ({p.url[:40]}) — AUTO-PAUSING!", "OK")
                    return "ANSWER"
                elif portal_state == "ANSWER":
                    log(f"MCUBE Landing Page ({p.url[:40]}): Call is CONNECTED ('On Call')!", "OK")
                    return "ANSWER"
                elif portal_state == "HANGUP":
                    return "HANGUP"
                elif portal_state == "BUSY":
                    log(f"MCUBE Landing Page ({p.url[:40]}): MCUBE confirmed call disconnected ('DNP' / 'BUSY')!", "WARN")
                    return "BUSY"
                elif portal_state == "PORTAL_CALL":
                    return "PORTAL_CALL"
            except Exception:
                pass

        # 2. Check Asterisk Confbridge channels on dialer.mcube.com
        if self.mcube and not self.mcube.is_closed():
            try:
                conf_state = await self.mcube.evaluate("""() => {
                    try {
                        if (typeof userAgent !== 'undefined' && userAgent && userAgent.sessions) {
                            for (let id in userAgent.sessions) {
                                let s = userAgent.sessions[id];
                                if (s && s.data) {
                                    if ((s.data.ConfbridgeChannels || []).length >= 2) return 'ANSWER';
                                    if ((s.data.ConfbridgeEvents || []).length >= 2) return 'ANSWER';
                                }
                            }
                        }
                    } catch(e) {}
                    return null;
                }""")
                if conf_state == "ANSWER":
                    log("MCUBE Softphone: Customer bridged into conference (ConfbridgeChannels >= 2)!", "OK")
                    return "ANSWER"
            except Exception:
                pass

        return None

    async def monitor_call(self):
        """
        Two-phase MCUBE Call Monitor (Softphone + Hardphone):
        Phase 1 (Waiting for Agent Accept):
          - Shows '⏳ WAITING FOR AGENT ACCEPT...' until either:
            * MCUBE Softphone (dialer.mcube.com) session becomes 'Established' (or shows active call timer), OR
            * Hardphone accepts & MCUBE Portal (vedantu.mcube.com) shows 'Calling' / 'On Call'.
        Phase 2 (Ringing Customer — waits UNTIL MCUBE confirms disconnect):
          - Shows '📞 RINGING CUSTOMER...' ONLY after agent's Softphone or Hardphone accepts.
          - Keeps ringing until MCUBE explicitly confirms disconnect (Softphone session ends/terminates,
            or Portal shows DNP/BUSY/HANGUP or 'Calling' notification closes), or customer answers!
        """
        self.ctrl.status("⏳ WAITING FOR AGENT ACCEPT...")
        self.ctrl.customer_answered.clear()
        self.ctrl.skip_lead.clear()
        self._call_answer_ts = 0.0
        self._allow_short_auto_disp = False

        await self.find_pages()

        start = time.time()
        last_tick = start
        agent_accepted = False
        saw_softphone_session = False
        saw_softphone_established = False
        saw_portal_calling = False
        saw_on_call = False
        accept_time = 0.0
        tick = 0

        # Wait up to 180s max safety cap while call is actively ringing;
        # if agent never accepts within RING_TIMEOUT (38s), move on.
        MAX_CALL_WAIT = 180

        while time.time() - start < MAX_CALL_WAIT:
            if self.ctrl.stopped:
                return "SKIPPED"

            # Sleep/wake detector during active call monitoring
            now = time.time()
            if now - last_tick > 12:
                log("Laptop wake detected during call monitoring; re-syncing browser...", "WARN")
                await asyncio.sleep(1.5)
                await self.ensure_connected()
                start += (now - last_tick)
                if accept_time:
                    accept_time += (now - last_tick)
            last_tick = time.time()

            elapsed = int(time.time() - start)

            # If agent never accepted on Softphone or Hardphone within RING_TIMEOUT, stop waiting
            if not agent_accepted and elapsed >= RING_TIMEOUT:
                log(f"Agent did not accept call within {RING_TIMEOUT}s — moving to next lead", "WARN")
                return "TIMEOUT"

            if agent_accepted:
                ring_secs = int(time.time() - accept_time)
                self.ctrl.status(f"📞 RINGING CUSTOMER... ({ring_secs}s)")
            else:
                wait_left = max(0, RING_TIMEOUT - elapsed)
                self.ctrl.status(f"⏳ WAITING FOR AGENT ACCEPT... ({wait_left}s)")

            if tick % 3 == 0:
                await self.dismiss_alerts()
            tick += 1

            if self.ctrl.customer_answered.is_set():
                log("Customer Answer confirmed via Controller!", "OK")
                if not self._call_answer_ts:
                    self._call_answer_ts = time.time()
                self._allow_short_auto_disp = True
                return "CONNECTED"

            if self.ctrl.skip_lead.is_set():
                log("Manual Skip clicked", "WARN")
                return "SKIPPED"

            # 1. Check MCUBE Portal & Confbridge
            status = await self.check_call_status()
            if status == "ANSWER":
                saw_on_call = True
                if not self._call_answer_ts:
                    self._call_answer_ts = time.time()
                self._allow_short_auto_disp = True
                log("📞 CALL STATUS: ANSWER / DISPOSITION CONFIRMED — AUTO-PAUSED!", "OK")
                return "CONNECTED"
            elif status == "HANGUP":
                if saw_on_call:
                    log("📞 MCUBE: Connected call hung up — AUTO-PAUSING for disposition!", "OK")
                    return "CONNECTED"
                log("MCUBE: Call ended (HANGUP without customer answer) — moving to next lead", "WARN")
                return "DNP"
            elif status == "BUSY":
                log("MCUBE: Call disconnected (DNP / BUSY) — moving to next lead", "WARN")
                return "DNP"
            elif status == "PORTAL_CALL":
                if not saw_portal_calling:
                    saw_portal_calling = True
                    log("MCUBE Portal: Active call detected (Hardphone/Softphone accepted).", "INFO")
                if not agent_accepted:
                    agent_accepted = True
                    accept_time = time.time()

            # 2. Monitor MCUBE Softphone (dialer.mcube.com) SIP.js session state
            if self.mcube and not self.mcube.is_closed():
                try:
                    sp = await self.mcube.evaluate("""() => {
                        let activeCount = 0;
                        let established = false;
                        let confBridged = false;
                        try {
                            if (typeof userAgent !== 'undefined' && userAgent && userAgent.sessions) {
                                for (let id in userAgent.sessions) {
                                    let s = userAgent.sessions[id];
                                    if (!s) continue;
                                    let st = String(s.state || '').toLowerCase();
                                    if (st !== 'terminated') {
                                        activeCount++;
                                    }
                                    if (st === 'established') {
                                        established = true;
                                    }
                                    if (s.data && ((s.data.ConfbridgeChannels || []).length >= 2 || (s.data.ConfbridgeEvents || []).length >= 2)) {
                                        confBridged = true;
                                    }
                                }
                            }
                        } catch(e) {}

                        const lower = (document.body.innerText || '').toLowerCase();
                        const hasTimer = /\\b0\\d:\\d{2}\\b/.test(lower);
                        const spRinging = hasTimer || lower.includes('call in progress') || lower.includes('connected');
                        const spEnded = lower.includes('call ended') || lower.includes('disconnected') ||
                            lower.includes('terminated') || lower.includes('busy') ||
                            lower.includes('rejected') || lower.includes('failed') ||
                            lower.includes('no answer');

                        return { activeCount, established: established || hasTimer, confBridged, spRinging, spEnded };
                    }""")

                    if sp.get("confBridged"):
                        log("MCUBE Softphone: Customer bridged into conference!", "OK")
                        if not self._call_answer_ts:
                            self._call_answer_ts = time.time()
                        self._allow_short_auto_disp = True
                        return "CONNECTED"

                    if sp.get("activeCount", 0) > 0:
                        saw_softphone_session = True

                    # Softphone accepted (Established or live timer) -> transition to RINGING!
                    if sp.get("established") or sp.get("spRinging"):
                        if not saw_softphone_established:
                            saw_softphone_established = True
                            log("MCUBE Softphone: Agent accepted call (Established) — Ringing customer!", "OK")
                        if not agent_accepted:
                            agent_accepted = True
                            accept_time = time.time()

                    # Explicit call-cut / ended text on Softphone
                    if sp.get("spEnded"):
                        await asyncio.sleep(1.0)
                        if await self.check_call_status() == "ANSWER":
                            return "CONNECTED"
                        log("MCUBE Softphone: Call disconnected / ended (DNP/BUSY) — moving to next lead", "WARN")
                        return "DNP"

                    # Softphone session was Established (agent accepted) and now closed -> call is disconnected!
                    if saw_softphone_established and sp.get("activeCount", 0) == 0 and not sp.get("spRinging"):
                        await asyncio.sleep(1.0)
                        if await self.check_call_status() == "ANSWER":
                            return "CONNECTED"
                        log("MCUBE Softphone: Call disconnected (session closed) — moving to next lead", "WARN")
                        return "DNP"

                    # Softphone incoming leg rang & terminated before agent accepted (missed/rejected)
                    if saw_softphone_session and not saw_softphone_established and not saw_portal_calling and sp.get("activeCount", 0) == 0 and elapsed >= 4:
                        await asyncio.sleep(1.2)
                        st_after = await self.check_call_status()
                        if st_after == "ANSWER":
                            return "CONNECTED"
                        if st_after != "PORTAL_CALL":
                            log("MCUBE Softphone: Incoming leg closed without accept (DNP/Rejected) — moving to next lead", "WARN")
                            return "DNP"
                except Exception:
                    pass

            # 3. Hardphone disconnect check: Portal was 'Calling' and now cleared without 'ANSWER'
            if saw_portal_calling and not saw_softphone_established:
                if status is None:
                    # Wait 1.2s to verify if it transitioned to ANSWER/BUSY or truly closed
                    await asyncio.sleep(1.2)
                    st_final = await self.check_call_status()
                    if st_final == "ANSWER":
                        return "CONNECTED"
                    if st_final != "PORTAL_CALL":
                        log("MCUBE Portal: Hardphone call ended without customer answer (DNP) — moving to next lead", "WARN")
                        return "DNP"

            await asyncio.sleep(0.6)

        if await self.check_call_status() == "ANSWER":
            return "CONNECTED"

        log("Max call wait reached without answer", "WARN")
        return "TIMEOUT"

    async def return_to_grid(self):
        """
        Return to Opportunity Management grid via GoBackToSource() with fast settle.
        """
        log("Returning to grid via GoBackToSource()...", "INFO")
        self.ctrl.status("🔙 RETURNING TO GRID...")

        if not await self.ensure_connected():
            return

        try:
            await self.lsq.evaluate("GoBackToSource()")
        except Exception:
            try:
                back_btn = self.lsq.locator("a[onclick*='GoBackToSource'], a:has-text('Back')").first
                if await back_btn.is_visible(timeout=1500):
                    await back_btn.click()
                else:
                    await self.lsq.goto(LSQ_MANAGE_URL)
            except Exception:
                try:
                    await self.lsq.goto(LSQ_MANAGE_URL)
                except Exception:
                    pass

        try:
            await self.lsq.wait_for_selector("table tbody tr", timeout=10000)
            await asyncio.sleep(0.4)
            log("Successfully returned to Opportunity grid!", "OK")
        except Exception:
            pass

    async def _select_mcube_mat_option(self, page: Page, select_id: str, option_text: str) -> bool:
        """Open an Angular Material mat-select by id and pick the matching mat-option."""
        try:
            sel = page.locator(f"#{select_id}").first
            try:
                await sel.wait_for(state="visible", timeout=2500)
            except Exception:
                return False
            cur_txt = ((await sel.inner_text()) or "").strip().lower()
            target_low = option_text.strip().lower()
            if cur_txt == target_low:
                return True
            await sel.scroll_into_view_if_needed(timeout=1500)
            await sel.click(timeout=3000)
            await asyncio.sleep(0.35)
            all_opts = page.locator("mat-option, .mat-option")
            try:
                await all_opts.first.wait_for(state="visible", timeout=2000)
            except Exception:
                await page.keyboard.press("Escape")
                return False
            exact_pat = re.compile(rf"^\s*{re.escape(option_text.strip())}\s*$", re.I)
            opt = all_opts.filter(has_text=exact_pat).first
            if await opt.count() == 0:
                opt = all_opts.filter(has_text=option_text).first
            if await opt.count() == 0:
                await page.keyboard.press("Escape")
                return False
            await opt.scroll_into_view_if_needed(timeout=1500)
            await opt.click(timeout=3000)
            await asyncio.sleep(0.45)
            return True
        except Exception:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            return False

    def _ensure_audio_sidecar(self) -> None:
        """Auto-start offline Whisper audio sidecar on 127.0.0.1:9225 if installed locally."""
        if is_port_open("127.0.0.1", 9225):
            return
        candidates = [
            os.path.dirname(os.path.abspath(__file__)),
            os.getcwd(),
            r"c:\Users\dadeb\OneDrive\Desktop\MCUBE AUTODIAL",
        ]
        for base in candidates:
            py_exe = os.path.join(base, ".venv", "Scripts", "python.exe")
            script = os.path.join(base, "audio_classifier.py")
            if os.path.exists(py_exe) and os.path.exists(script):
                try:
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.Popen([py_exe, script], cwd=base, creationflags=flags)
                    log("🤖 Started offline Whisper voice classifier sidecar (127.0.0.1:9225).", "OK")
                except Exception as e:
                    log(f"Audio sidecar launch note: {e}", "WARN")
                return

    async def _audio_sidecar_post(self, endpoint: str, payload: Optional[dict] = None, timeout_s: float = 2.0) -> dict:
        """Talk to optional offline Whisper sidecar on 127.0.0.1:9225 (zero cloud PII)."""
        import urllib.request
        def _do():
            req = urllib.request.Request(
                f"http://127.0.0.1:9225{endpoint}",
                data=json.dumps(payload or {}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        try:
            return await asyncio.to_thread(_do)
        except Exception:
            return {}

    async def _is_disp_form_open(self, page: Page) -> bool:
        """Detect visible MCUBE Disposition Form (safe for position:fixed overlays where offsetParent is null)."""
        try:
            return bool(await page.evaluate("""() => {
                const isVis = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 10 && r.height > 10;
                };
                const dispSel = document.querySelector('#disposition');
                if (isVis(dispSel)) return true;
                const overlays = [...document.querySelectorAll('.cdk-overlay-pane, .dialerclass')];
                return overlays.some(ov => isVis(ov) && (ov.innerText || '').toUpperCase().includes('DISPOSITION'));
            }"""))
        except Exception:
            return False

    async def _click_mcube_submit(self, page: Page) -> bool:
        """Wait briefly for MCUBE Disposition Submit button to enable and click it."""
        sub_btn = page.locator(".cdk-overlay-pane button[type='submit'], .dialerclass button[type='submit']").first
        for _ in range(4):
            if await sub_btn.count() > 0 and await sub_btn.is_enabled():
                await sub_btn.click(timeout=3000)
                await asyncio.sleep(0.5)
                return True
            await asyncio.sleep(0.35)
        return False

    async def prefill_mcube_disposition(self, page: Page, l1_text: str, l2_text: str = "", l3_text: str = "", l4_text: str = "") -> bool:
        """Pre-fill MCUBE Disposition Form (all 4 cascading levels) for auto-submit or 1-click submit."""
        try:
            await asyncio.sleep(0.3)
            if not await self._select_mcube_mat_option(page, "disposition", "online"):
                return False
            if l1_text and not await self._select_mcube_mat_option(page, "l1", l1_text):
                return False
            if l2_text:
                await self._select_mcube_mat_option(page, "l2", l2_text)
            if l3_text:
                await self._select_mcube_mat_option(page, "l3", l3_text)
            if l4_text:
                await self._select_mcube_mat_option(page, "l4", l4_text)
            return True
        except Exception:
            return False

    async def _is_call_still_active(self, portal_page: Page) -> bool:
        """
        Return True if the call is still active on either MCUBE Softphone or Portal,
        or if call-end has NOT been explicitly confirmed yet (fail-safe: never
        submit disposition before the call actually ends).
        """
        softphone_active = False
        try:
            if self.mcube and not self.mcube.is_closed():
                sp = await self.mcube.evaluate("""() => {
                    try {
                        if (typeof userAgent !== 'undefined' && userAgent && userAgent.sessions) {
                            for (let id in userAgent.sessions) {
                                let s = userAgent.sessions[id];
                                if (!s) continue;
                                let st = String(s.state || '').toLowerCase();
                                if (st && st !== 'terminated') {
                                    return { active: true, state: st };
                                }
                            }
                        }
                    } catch(e) {}
                    return { active: false };
                }""")
                softphone_active = bool(sp and sp.get("active"))
        except Exception:
            pass

        if softphone_active:
            return True

        try:
            portal = await portal_page.evaluate("""() => {
                const isVis = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const visibleNotifs = [...document.querySelectorAll('.call-notification')].filter(isVis);
                const notifTxt = visibleNotifs.map(n => n.innerText || '').join(' ').toUpperCase();
                const ov = [...document.querySelectorAll('.cdk-overlay-pane, .dialerclass')].find(isVis) || null;
                const badge = ov ? ov.querySelector('.call-sec span, .badge, .status') : null;
                const badgeTxt = isVis(badge) ? (badge.innerText || '').toUpperCase() : '';
                const combined = `${notifTxt} ${badgeTxt}`;

                const explicitlyEnded = (
                    combined.includes('HANGUP') ||
                    combined.includes('DISCONNECTED') ||
                    combined.includes('ENDED') ||
                    combined.includes('DNP') ||
                    combined.includes('BUSY') ||
                    combined.includes('NO ANSWER') ||
                    combined.includes('FAILED') ||
                    combined.includes('CANCEL')
                );
                const explicitlyActive = (
                    combined.includes('ON CALL') ||
                    combined.includes('CALLING') ||
                    combined.includes('RINGING') ||
                    combined.includes('CONNECTED')
                );
                // Also check if Hangup/End Call button is still visible on portal
                const hangBtn = ov ? ov.querySelector('button[title*="Hangup" i], button[title*="End" i], .hangup-btn') : null;
                return { explicitlyEnded, explicitlyActive, hasHangBtn: isVis(hangBtn) };
            }""")
            if portal.get("explicitlyActive") or portal.get("hasHangBtn"):
                return True
            # Neither Softphone session nor Portal active/hangup indicator is present -> call has ended
            return False
        except Exception:
            return True

    async def auto_submit_non_contact_disposition(self, page: Page) -> bool:
        """
        Auto-fill & submit MCUBE Disposition Form for <15s calls:
        online -> Non Contact -> Online School Pitched? -> No -> Submit.
        """
        try:
            await asyncio.sleep(0.35)
            if not await self._select_mcube_mat_option(page, "disposition", "online"):
                return False
            if not await self._select_mcube_mat_option(page, "l1", "Non Contact"):
                return False
            await self._select_mcube_mat_option(page, "l2", "Online School Pitched?")
            await self._select_mcube_mat_option(page, "l3", "No")

            if await self._click_mcube_submit(page):
                log("⚡ Auto-submitted MCUBE Disposition: online → Non Contact → Online School Pitched? → No (<15s call)", "OK")
                self.ctrl.status("⚡ AUTO-DISP: NON CONTACT (<15s)")
                return True
            log("Auto-disposition skipped: Submit button remained disabled.", "WARN")
            return False
        except Exception as e:
            log(f"Auto-disposition error (falling back to manual): {e}", "WARN")
            return False

    async def handle_dnp_disposition_form(self) -> None:
        """
        After a DNP/TIMEOUT call ends, check if MCUBE opened a Disposition Form
        popup on vedantu.mcube.com; if so, auto-fill & submit Non Contact cleanly.
        """
        try:
            for _ in range(3):
                for p in self.mcube_pages:
                    if p.is_closed() or "vedantu.mcube.com" not in p.url.lower():
                        continue
                    try:
                        disp_open = await self._is_disp_form_open(p)
                        if disp_open and not await self._is_call_still_active(p):
                            await self.auto_submit_non_contact_disposition(p)
                            return
                    except Exception:
                        pass
                await asyncio.sleep(0.5)
        except Exception:
            pass

    async def wait_for_disposition(self):
        """
        Auto-pause on connected call and wait until disposition is sent or agent resumes.
        Will NOT proceed until agent finishes speaking and disposition is saved.
        """
        self.ctrl.paused = True
        self.ctrl.status("🗣️ CALL CONNECTED — AUTO-PAUSED")
        self.ctrl.disposition_done.clear()
        self.ctrl.resume_event.clear()
        self._last_ai_disp = ""
        self._last_ai_note = ""
        self._last_voice_score = -1.0
        self._last_voice_signals = []
        asyncio.create_task(self._audio_sidecar_post("/start", timeout_s=1.5))

        log("=" * 65, "OK")
        log("📞 CUSTOMER CONNECTED — DIALER AUTO-PAUSED", "OK")
        log("👉 Lead Details open. Speak with customer and save disposition in LeadSquared.", "INFO")
        log("👉 Auto-dialer will remain PAUSED until disposition is saved or 'Disposition Done' is clicked.", "INFO")
        log("=" * 65, "OK")

        disposition_saved = asyncio.Event()

        def on_lsq_response(resp):
            try:
                if resp.status in (200, 201) and resp.request.method == "POST":
                    url = resp.url.lower()
                    if any(k in url for k in ["save", "createactivity", "updateopportunity", "postactivity", "processform", "customaction"]):
                        if not any(k in url for k in ["track", "ping", "notification", "keepalive", "log", "analytics", "presence"]):
                            log(f"LeadSquared disposition save detected: {resp.url[:70]}", "OK")
                            disposition_saved.set()
            except Exception:
                pass

        def on_mcube_response(resp):
            try:
                if resp.status in (200, 201) and resp.request.method in ("POST", "PUT"):
                    url = resp.url.lower()
                    if any(k in url for k in ["disposition", "savedisposition", "calldisposition", "updatedisposition", "submitdisposition"]):
                        if not any(k in url for k in ["get", "list", "fetch", "count", "status", "ping", "notification"]):
                            log(f"MCUBE disposition save detected: {resp.url[:70]}", "OK")
                            disposition_saved.set()
            except Exception:
                pass

        if self.lsq:
            try:
                self.lsq.on("response", on_lsq_response)
            except Exception:
                pass

        for p in self.mcube_pages:
            try:
                if not p.is_closed():
                    p.on("response", on_mcube_response)
            except Exception:
                pass

        saw_mcube_disp_open = False
        prefill_base_done = False
        auto_disp_done = False
        auto_disp_attempts = 0
        cached_ai_res: Optional[dict] = None
        call_ended_streak = 0
        try:
            # Stay paused until:
            # 1) LeadSquared disposition POST is caught, OR
            # 2) MCUBE disposition POST is caught, OR
            # 3) MCUBE Disposition Form popup (.cdk-overlay-pane) was open and then closed/submitted, OR
            # 4) User clicks "Disposition Done (Resume)"
            while not self.ctrl.disposition_done.is_set() and not disposition_saved.is_set() and not self.ctrl.stopped:
                if not self.ctrl.paused:
                    break

                # Refresh mcube_pages dynamically if vedantu.mcube.com was opened later
                if not any((not mp.is_closed() and "vedantu.mcube.com" in (mp.url or "").lower()) for mp in self.mcube_pages):
                    if self.browser and self.browser.contexts:
                        for ctx in self.browser.contexts:
                            for cp in ctx.pages:
                                if not cp.is_closed() and "vedantu.mcube.com" in (cp.url or "").lower() and cp not in self.mcube_pages:
                                    self.mcube_pages.append(cp)
                                    try:
                                        cp.on("response", on_mcube_response)
                                    except Exception:
                                        pass

                # Poll MCUBE Disposition Form open -> closed transition for auto-resume
                for p in self.mcube_pages:
                    if p.is_closed() or "vedantu.mcube.com" not in (p.url or "").lower():
                        continue
                    try:
                        disp_open = await self._is_disp_form_open(p)
                        if disp_open:
                            saw_mcube_disp_open = True
                            if not prefill_base_done:
                                if await self._select_mcube_mat_option(p, "disposition", "online"):
                                    prefill_base_done = True

                            still_on_call = await self._is_call_still_active(p)
                            if still_on_call:
                                call_ended_streak = 0
                            else:
                                call_ended_streak += 1

                            call_dur_now = time.time() - (self._call_answer_ts or time.time())
                            # After call end is confirmed (2 polls), auto-submit <15s or >=15s voice-classified disposition
                            if call_ended_streak >= 2 and not auto_disp_done and auto_disp_attempts < 3:
                                auto_disp_attempts += 1
                                log(f"📞 Call ended after {int(call_dur_now)}s — processing auto-disposition (try {auto_disp_attempts}/3)...", "INFO")
                                if self._allow_short_auto_disp and call_dur_now < 15.0:
                                    asyncio.create_task(self._audio_sidecar_post("/cancel", timeout_s=1.0))
                                    if await self.auto_submit_non_contact_disposition(p):
                                        self._last_ai_disp = "Non Contact"
                                        auto_disp_done = True
                                        disposition_saved.set()
                                        break
                                else:
                                    if cached_ai_res is None:
                                        cached_ai_res = await self._audio_sidecar_post(
                                            "/stop_and_classify",
                                            {"call_dur_sec": int(call_dur_now)},
                                            timeout_s=20.0,
                                        )
                                    ai_res = cached_ai_res or {}
                                    l1_pred = str(ai_res.get("l1") or "").strip()
                                    l2_pred = str(ai_res.get("l2") or "").strip()
                                    l3_pred = str(ai_res.get("l3") or "Online School Pitched?").strip()
                                    l4_pred = str(ai_res.get("l4") or "No").strip()
                                    conf = float(ai_res.get("confidence") or 0.0)
                                    tr_snip = str(ai_res.get("transcript") or "").strip()
                                    if "voice_score" in ai_res:
                                        self._last_voice_score = float(ai_res.get("voice_score") or -1.0)
                                        self._last_voice_signals = list(ai_res.get("voice_signals") or [])
                                    if l1_pred and conf >= 0.70:
                                        self._last_ai_disp = l1_pred
                                        if tr_snip:
                                            self._last_ai_note = f"[AutoDialer Call Summary ({int(call_dur_now)}s) | Voice={int(max(0.0, self._last_voice_score)*100)}% | {l1_pred} ({int(conf*100)}%)]: {tr_snip[:420]}"
                                        chosen_l1, chosen_l2, chosen_l3, chosen_l4 = l1_pred, l2_pred, l3_pred, l4_pred
                                        src_tag = f"AI {int(conf*100)}%"
                                        can_auto_submit = conf >= 0.75
                                    else:
                                        chosen_l1, chosen_l2, chosen_l3, chosen_l4 = "WFC", "Warm Followup", "Online School Pitched?", "No"
                                        src_tag = "Default"
                                        can_auto_submit = False
                                    if await self.prefill_mcube_disposition(p, chosen_l1, chosen_l2, chosen_l3, chosen_l4):
                                        auto_disp_done = True
                                        if can_auto_submit and await self._click_mcube_submit(p):
                                            log(f"🤖 Auto-submitted ({src_tag}): online → {chosen_l1} → {chosen_l2}", "OK")
                                            self.ctrl.status(f"🤖 Auto-Submitted: {chosen_l1}")
                                            disposition_saved.set()
                                            break
                                        log(f"⚡ Pre-filled ({src_tag}): online → {chosen_l1} → {chosen_l2} (1-click Submit ready)", "OK")
                                        self.ctrl.status(f"⚡ Pre-filled: {chosen_l1} (1-Click Submit)")
                        elif saw_mcube_disp_open and not disp_open:
                            log("MCUBE Disposition Form submitted/closed — AUTO-RESUMING!", "OK")
                            disposition_saved.set()
                            break
                    except Exception as e:
                        log(f"MCUBE disposition poll note: {e}", "WARN")

                if disposition_saved.is_set():
                    break
                await asyncio.sleep(0.5)
        finally:
            asyncio.create_task(self._audio_sidecar_post("/cancel", timeout_s=1.0))
            if self.lsq:
                try:
                    self.lsq.remove_listener("response", on_lsq_response)
                except Exception:
                    pass
            for p in self.mcube_pages:
                try:
                    if not p.is_closed():
                        p.remove_listener("response", on_mcube_response)
                except Exception:
                    pass

        self.ctrl.paused = False
        log("✅ Disposition saved! Returning to grid for next lead...", "OK")
        await asyncio.sleep(DELAY_AFTER_CONNECTED)

    async def get_current_grid_page(self) -> int:
        """Detect current active page number in the LeadSquared grid pagination."""
        try:
            val = await self.lsq.evaluate("""() => {
                const active = document.querySelector('li.active, .pagination .active, .page-item.active, [class*="pagination"] [class*="active"], [class*="pagination"] [class*="selected"]');
                if (active) {
                    const txt = active.innerText.trim();
                    const num = parseInt(txt, 10);
                    if (!isNaN(num)) return num;
                }
                const pageInput = document.querySelector('input.ui-pg-input, input[id*="pager"]');
                if (pageInput && pageInput.value) {
                    const num = parseInt(pageInput.value, 10);
                    if (!isNaN(num)) return num;
                }
                return 1;
            }""")
            return int(val) if val else 1
        except Exception:
            return 1

    async def go_to_grid_page(self, target_page: int) -> bool:
        """Navigate to a specific page number in the grid pagination."""
        current = await self.get_current_grid_page()
        if current == target_page:
            return True

        log(f"Grid is on Page {current}. Navigating to Page {target_page}...", "INFO")
        self.ctrl.status(f"📄 GOING TO PAGE {target_page}...")

        # 1. Try clicking the exact page number button
        try:
            clicked = await self.lsq.evaluate("""(target) => {
                const links = Array.from(document.querySelectorAll('.pagination a, .pagination button, [class*="pager"] a, [class*="pager"] button, [class*="pagination"] *'));
                for (const l of links) {
                    if (l.innerText.trim() === String(target) && l.offsetParent !== null) {
                        l.click();
                        return true;
                    }
                }
                return false;
            }""", target_page)
            if clicked:
                await asyncio.sleep(2)
                await self.lsq.wait_for_selector("table tbody tr", timeout=10000)
                log(f"Navigated to Page {target_page} via page number button!", "OK")
                return True
        except Exception:
            pass

        # 2. Advance page by page if direct click failed
        while current < target_page:
            success = await self.click_next_page()
            if not success:
                break
            await asyncio.sleep(2)
            new_page = await self.get_current_grid_page()
            if new_page <= current:
                break
            current = new_page

        return current == target_page

    async def click_next_page(self):
        """Click next page in grid pagination (supporting icons, next siblings, and text arrows)."""
        log("Advancing to next grid page...", "INFO")
        self.ctrl.status("📄 NEXT PAGE...")

        # Strategy 1: JavaScript evaluation targeting next arrow, next sibling, or icon
        try:
            result = await self.lsq.evaluate("""() => {
                // 1. Next button by selector
                const nextSelectors = [
                    'li.next:not(.disabled) a',
                    'li.next:not(.disabled) button',
                    'a[title*="Next" i]:not(.disabled)',
                    'button[title*="Next" i]:not(.disabled)',
                    'a[aria-label*="Next" i]',
                    'button[aria-label*="Next" i]',
                    '.pagination a:has(.fa-angle-right)',
                    '.pagination a:has(.fa-chevron-right)',
                    '.pagination button:has(.fa-angle-right)',
                    '.pagination button:has(.fa-chevron-right)',
                    'td[id*="next"]:not(.ui-state-disabled)'
                ];
                for (const sel of nextSelectors) {
                    try {
                        const el = document.querySelector(sel);
                        if (el && el.offsetParent !== null) {
                            el.click();
                            return { success: true, method: sel };
                        }
                    } catch (e) {}
                }

                // 2. Next sibling of active page in pagination
                const active = document.querySelector('li.active, .pagination .active, .page-item.active, [class*="pagination"] [class*="active"]');
                if (active) {
                    let next = active.nextElementSibling;
                    while (next) {
                        if (next.classList.contains('disabled')) return { success: false, reason: 'disabled' };
                        const clickable = next.querySelector('a, button') || next;
                        if (clickable && clickable.click) {
                            clickable.click();
                            return { success: true, method: 'next_sibling', text: clickable.innerText };
                        }
                        next = next.nextElementSibling;
                    }
                }

                // 3. Any element with text '>', '»', '›', or 'Next'
                const allLinks = Array.from(document.querySelectorAll('.pagination a, .pagination button, [class*="pager"] a, [class*="pager"] button, tfoot a, tfoot button'));
                for (const l of allLinks) {
                    const txt = l.innerText.trim();
                    if ((txt === '>' || txt === '»' || txt === '›' || txt.toLowerCase() === 'next') && l.offsetParent !== null) {
                        if (l.parentElement && l.parentElement.classList.contains('disabled')) {
                            return { success: false, reason: 'disabled' };
                        }
                        l.click();
                        return { success: true, method: 'text_arrow', text: txt };
                    }
                }

                return { success: false, reason: 'not_found' };
            }""")

            if result and result.get("success"):
                log(f"Clicked Next Page ({result.get('method')} {result.get('text', '')})", "OK")
                await asyncio.sleep(2)
                try:
                    await self.lsq.wait_for_selector("table tbody tr", timeout=10000)
                except Exception:
                    pass
                return True
            elif result and result.get("reason") == "disabled":
                log("Next page button is disabled - reached end of grid", "WARN")
                return False
        except Exception as e:
            log(f"JS pagination click warning: {e}", "WARN")

        # Strategy 2: Playwright locators fallback
        locators = [
            "a:has(.fa-angle-right)",
            "button:has(.fa-angle-right)",
            "a:has(.fa-chevron-right)",
            "button:has(.fa-chevron-right)",
            "a[title*='Next']",
            "button[title*='Next']",
            "li.next:not(.disabled) a",
            "a:has-text('>')",
            "a:has-text('›')",
            "a:has-text('»')"
        ]
        for sel in locators:
            try:
                btn = self.lsq.locator(sel).first
                if await btn.is_visible(timeout=1000):
                    parent_cls = await btn.evaluate("el => el.parentElement ? el.parentElement.className : ''")
                    if "disabled" in parent_cls.lower():
                        return False
                    await btn.click()
                    await asyncio.sleep(2)
                    try:
                        await self.lsq.wait_for_selector("table tbody tr", timeout=10000)
                    except Exception:
                        pass
                    log(f"Clicked Next Page via locator '{sel}'", "OK")
                    return True
            except Exception:
                continue

        return False

    def save_session_state(self, page_num):
        """Save current page state so dialer can resume seamlessly after restarting."""
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump({"last_page": page_num, "updated_at": ts()}, f, indent=2)
        except Exception:
            pass

    def load_saved_page(self):
        """Load last active page from session_state.json if available."""
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return int(data.get("last_page", 1))
            except Exception:
                pass
        return 1

    async def run(self):
        loop = asyncio.get_event_loop()
        self._ensure_audio_sidecar()

        # First-launch LeadSquared API Key Prompt (for LeadRanker Top-50)
        if not self.creds.is_configured():
            def _test_fn(cand: LSQCredentials):
                return LeadSquaredClient(cand).test_connection_sync(cand)
            self.creds = await asyncio.to_thread(prompt_lsq_credentials_dialog, self.creds, _test_fn, False)
            if self.creds and self.creds.is_configured():
                self.lsq_client = LeadSquaredClient(self.creds)
                self.ranker.client = self.lsq_client

        # Priority: CLI argument > config.json > saved session state > Page 1
        saved_page = self.load_saved_page()
        start_page = START_PAGE if START_PAGE > 1 else saved_page
        if start_page < 1:
            start_page = 1

        self.ctrl = MiniController(
            loop,
            initial_page=start_page,
            strategy_mode=self.creds.strategy_mode,
            on_mode_change=self._handle_mode_change,
            on_keys_click=self._handle_keys_click,
        )

        if not await self.connect():
            self.ctrl._stop()
            return

        self.ctrl.status("✅ READY")
        log("=" * 65, "INFO")
        log(f"Auto-Dialer Active | URL: {LSQ_MANAGE_URL}", "OK")
        log(f"LeadRanker Top-50: {'ENABLED' if (self.lsq_client and self.creds.is_configured()) else 'GRID-ONLY'} | Mode: {self.creds.strategy_mode}", "INFO")
        log("=" * 65, "INFO")

        current_grid_page = start_page
        self.save_session_state(current_grid_page)

        try:
            while not self.ctrl.stopped:
                try:
                    if not await self.ensure_connected():
                        await asyncio.sleep(2)
                        continue

                    # Handle API Keys update button
                    if self._keys_update_requested:
                        self._keys_update_requested = False
                        def _test_fn2(cand: LSQCredentials):
                            return LeadSquaredClient(cand).test_connection_sync(cand)
                        new_creds = await asyncio.to_thread(prompt_lsq_credentials_dialog, self.creds, _test_fn2, True)
                        if new_creds and new_creds.is_configured():
                            self.creds = new_creds
                            self.lsq_client = LeadSquaredClient(self.creds)
                            self.ranker.client = self.lsq_client
                            self.ranker.last_refresh_ts = 0.0

                    # Update KPI display
                    eff_mode = self.ranker.stats.resolve_effective_mode(self.creds.strategy_mode)
                    q_len = len(self.ranker.top_queue) + len(self.ranker.overflow_queue)
                    self.ctrl.update_kpi(self.ranker.stats.dials, self.ranker.stats.talktime_sec, q_len, eff_mode)

                    # Handle user jumping to a different page via controller widget
                    if self.ctrl.page_jump_requested:
                        target = self.ctrl.requested_page
                        self.ctrl.page_jump_requested = False
                        log(f"Page jump requested by user: Navigating to Page {target}...", "CALL")
                        self.ctrl.status(f"📄 JUMPING TO PAGE {target}...")
                        current_grid_page = target
                        await self.go_to_grid_page(target)
                        self.ctrl.set_page_display(current_grid_page)
                        self.save_session_state(current_grid_page)
                        await asyncio.sleep(1)

                    # Handle pause (still allow manual ranking refresh while paused)
                    if self.ctrl.paused:
                        self.ctrl.status("⏸️ PAUSED")
                        log("Auto-Dialer paused. Click Pause again to resume.", "WARN")
                        self.ctrl.resume_event.clear()
                        while self.ctrl.paused and not self.ctrl.stopped:
                            if self.ctrl.refresh_ranks_requested:
                                await self._handle_manual_rank_refresh(eff_mode)
                                self.ctrl.status("⏸️ PAUSED (RANKINGS REFRESHED)")
                            try:
                                await asyncio.wait_for(self.ctrl.resume_event.wait(), timeout=0.5)
                            except asyncio.TimeoutError:
                                continue
                        self.ctrl.resume_event.clear()
                        continue

                    # Handle manual Refresh Rankings button
                    if self.ctrl.refresh_ranks_requested:
                        await self._handle_manual_rank_refresh(eff_mode)

                    # Do NOT dial any calls until LeadSquared is logged in
                    if not await self.ensure_lsq_logged_in():
                        continue

                    # Hourly Top-50 refresh if LeadSquared API is configured
                    if self.lsq_client and self.creds.is_configured() and self.ranker.needs_refresh():
                        self.ctrl.status("🧠 RANKING TOP-50 LEADS...")
                        try:
                            await self.ranker.refresh_top_50(
                                configured_mode=self.creds.strategy_mode,
                                extra_excludes=EXCLUDE_SUB_STAGES,
                                log_fn=log,
                                status_fn=self.ctrl.status,
                            )
                        except Exception as re_err:
                            log(f"LeadRanker sync warning (falling back to cached/grid): {re_err}", "WARN")
                        q_len = len(self.ranker.top_queue) + len(self.ranker.overflow_queue)
                        self.ctrl.update_kpi(self.ranker.stats.dials, self.ranker.stats.talktime_sec, q_len, eff_mode)

                    # Try popping next Top-50 ranked lead first
                    ranked_lead = self.ranker.pop_next_lead() if (self.lsq_client and self.creds.is_configured()) else None
                    lead = None

                    if ranked_lead:
                        open_res = await self.open_ranked_lead(ranked_lead)
                        if open_res != "OK":
                            continue
                        lead = {
                            "name": ranked_lead["name"],
                            "stage": ranked_lead.get("stage", ""),
                            "key": ranked_lead["prospect_id"],
                        }
                    else:
                        if self.creds.strategy_mode == "FRESH_ASSIGNED":
                            self.ctrl.status("✨ NO UNTOUCHED ASSIGNED LEADS")
                            log("No untouched Assigned leads found. Waiting 15s (click Refresh or switch Mode)...", "WARN")
                            for _ in range(15):
                                if (
                                    self.ctrl.stopped
                                    or self.ctrl.paused
                                    or self.ctrl.refresh_ranks_requested
                                    or self.creds.strategy_mode != "FRESH_ASSIGNED"
                                ):
                                    break
                                await asyncio.sleep(1)
                            continue

                        # Grid-mode fallback (when API keys skipped or API queue exhausted)
                        self.ctrl.status(f"🔍 SCANNING PAGE {current_grid_page}...")
                        await self.ensure_on_grid()

                        if current_grid_page > 1:
                            page_now = await self.get_current_grid_page()
                            if page_now != current_grid_page:
                                await self.go_to_grid_page(current_grid_page)

                        self.ctrl.set_page_display(current_grid_page)
                        self.save_session_state(current_grid_page)

                        leads = await self.get_matching_rows()
                        log(f"[Page {current_grid_page}] Found {len(leads)} unprocessed leads", "INFO")

                        if not leads:
                            self.ctrl.status(f"📄 ADVANCING FROM PAGE {current_grid_page}...")
                            log(f"Finished leads on Page {current_grid_page}. Moving to Page {current_grid_page + 1}...", "INFO")
                            has_next = await self.click_next_page()
                            if has_next:
                                current_grid_page += 1
                                log(f"Successfully arrived at Page {current_grid_page}!", "OK")
                                self.ctrl.status(f"📄 PAGE {current_grid_page}")
                                self.ctrl.set_page_display(current_grid_page)
                                self.save_session_state(current_grid_page)
                                await asyncio.sleep(0.8)
                                continue
                            else:
                                self.ctrl.status("⏳ NO MORE LEADS - WAITING 10s")
                                log(f"Reached final grid page (Page {current_grid_page}). Waiting 10s before looping from Page 1...", "WARN")
                                await asyncio.sleep(10)
                                current_grid_page = 1
                                await self.go_to_grid_page(1)
                                self.ctrl.set_page_display(1)
                                self.save_session_state(1)
                                self.processed.clear()
                                continue

                        lead = leads[0]
                        self.processed.add(lead["key"])
                        if not await self.click_opportunity(lead):
                            continue

                    # Check Stage, Sub Stage & Super Sub Stage before calling (never dial Demo Done, Deferred Hot, Wave Form, Language Barrier, etc.)
                    stages = await self.get_lead_sub_stages()
                    stg = stages.get("stage", "").strip() or lead.get("stage", "").strip()
                    sub = stages.get("sub_stage", "").strip()
                    super_sub = stages.get("super_sub_stage", "").strip()
                    if stg or sub or super_sub:
                        log(f"Lead Stage: '{stg}' | Sub Stage: '{sub}' | Super Sub Stage: '{super_sub}'", "INFO")

                    should_skip = False
                    skip_reason = ""
                    for exc in EXCLUDE_SUB_STAGES:
                        exc_lower = exc.lower()
                        if stg and exc_lower in stg.lower():
                            should_skip = True
                            skip_reason = f"Stage is '{stg}' matches excluded '{exc}'"
                            break
                        if sub and exc_lower in sub.lower():
                            should_skip = True
                            skip_reason = f"Sub Stage is '{sub}' matches excluded '{exc}'"
                            break
                        if super_sub and exc_lower in super_sub.lower():
                            should_skip = True
                            skip_reason = f"Super Sub Stage is '{super_sub}' matches excluded '{exc}'"
                            break

                    if should_skip:
                        log(f"🚫 SKIPPING LEAD ({lead['name']}): {skip_reason}", "WARN")
                        self.ctrl.status(f"🚫 SKIPPED ({sub or super_sub or stg})")
                        if not ranked_lead:
                            await asyncio.sleep(0.5)
                            await self.return_to_grid()
                        continue

                    # 4. Click the phone number & confirm (with 2-hour cooldown guard)
                    phone_res = await self.find_and_click_phone()
                    if phone_res == "COOLDOWN":
                        if not ranked_lead:
                            await self.return_to_grid()
                        continue
                    if not phone_res:
                        log("Skipping lead - phone link unavailable", "WARN")
                        self.dnp += 1
                        self.ctrl.stats(self.dialed, self.connected, self.dnp)
                        if not ranked_lead:
                            await self.return_to_grid()
                        continue

                    self.dialed += 1
                    self.ctrl.stats(self.dialed, self.connected, self.dnp)

                    # 5. Monitor call on MCUBE Softphone & Portal
                    await asyncio.sleep(0.8)
                    result = await self.monitor_call()

                    # 6. Handle Call Result & Feed Outcome to LeadRanker
                    if result == "CONNECTED":
                        call_connected_at = self._call_answer_ts or time.time()
                        log("=" * 65, "OK")
                        log(f"📞 CALL STATUS: ANSWER — AUTO-PAUSED ON LEAD: {lead['name']}", "OK")
                        log("👉 Auto-dialer paused. Talk to lead and save disposition in LeadSquared.", "INFO")
                        log("=" * 65, "OK")
                        self.connected += 1
                        self.ctrl.stats(self.dialed, self.connected, self.dnp)
                        play_connected_chime()
                        await self.wait_for_disposition()
                        fallback_talk_sec = max(1, int(time.time() - call_connected_at))
                        lsq_talk_sec = 0
                        if self.lsq_client and self.creds.is_configured() and lead.get("key"):
                            await asyncio.sleep(1.0)
                            lsq_talk_sec = await self.ranker.fetch_latest_call_duration_sec(lead["key"])
                        talk_sec = lsq_talk_sec if lsq_talk_sec > 0 else fallback_talk_sec
                        src_lbl = "LSQ/MCUBE" if lsq_talk_sec > 0 else "Timer"
                        log(f"⏱️ Talktime recorded: {talk_sec}s ({src_lbl})", "INFO")
                        if self._last_ai_note and self.lsq_client and self.creds.is_configured() and lead.get("key"):
                            if await self.lsq_client.create_lead_note(lead["key"], self._last_ai_note):
                                log("📝 Saved offline call summary note to LeadSquared.", "OK")
                        self.ranker.record_call_outcome(
                            ranked_lead,
                            connected=True,
                            talk_sec=talk_sec,
                            ai_disp=self._last_ai_disp,
                            voice_score=self._last_voice_score,
                            voice_signals=self._last_voice_signals,
                        )
                        q_len = len(self.ranker.top_queue) + len(self.ranker.overflow_queue)
                        self.ctrl.update_kpi(self.ranker.stats.dials, self.ranker.stats.talktime_sec, q_len, eff_mode)
                        if not ranked_lead:
                            await self.return_to_grid()

                    elif result in ("DNP", "TIMEOUT"):
                        log(f"CALL {result}: {lead['name']}", "WARN")
                        self.dnp += 1
                        self.ctrl.stats(self.dialed, self.connected, self.dnp)
                        self.ctrl.status(f"❌ {result}")
                        self.ranker.record_call_outcome(ranked_lead, connected=False, talk_sec=0)
                        await asyncio.sleep(DELAY_AFTER_DNP)
                        if not ranked_lead:
                            await self.return_to_grid()

                    elif result == "SKIPPED":
                        log(f"LEAD SKIPPED: {lead['name']}", "WARN")
                        if not ranked_lead:
                            await self.return_to_grid()

                    # Keep Python memory footprint lean on low-spec systems
                    if self.dialed % 15 == 0:
                        gc.collect()

                    await asyncio.sleep(0.4)

                except Exception as loop_err:
                    # Resilient self-healing loop: never crash on sleep/wake, network drop, or closed tab!
                    log(f"Recovered from loop error (auto-healing): {loop_err}", "WARN")
                    self.ctrl.status("🔄 RECOVERING CONNECTION...")
                    await asyncio.sleep(2.0)
                    await self.ensure_connected()

        except Exception as e:
            log(f"Execution Error: {e}", "ERR")
            import traceback
            traceback.print_exc()
        finally:
            log("=" * 65, "INFO")
            log(f"Summary: Dialed={self.dialed} | Connected={self.connected} | DNP={self.dnp}", "OK")
            log("=" * 65, "INFO")
            if self.pw:
                try:
                    await self.pw.stop()
                except Exception:
                    pass


def show_fatal_error(title, msg):
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(msg), str(title), 0x10)
            return
    except Exception:
        pass
    try:
        import tkinter.messagebox as mb
        mb.showerror(str(title), str(msg))
    except Exception:
        pass
    print(f"[{title}] {msg}")

if __name__ == "__main__":
    try:
        asyncio.run(AutoDialer().run())
    except KeyboardInterrupt:
        print("\n[!] Auto-Dialer stopped.")
        sys.exit(0)
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"\n[{ts()}] [CRITICAL] {tb}\n")
        except Exception:
            pass
        show_fatal_error("MCUBE Auto-Dialer Error", f"MCUBE Auto-Dialer encountered an error:\n\n{e}\n\nPlease check autodialer.log or ensure Google Chrome is available.")
        sys.exit(1)
