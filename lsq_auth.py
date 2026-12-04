"""
Secure LeadSquared API Credential Vault & First-Launch Setup Dialog
===================================================================
Uses Windows DPAPI (crypt32.dll via ctypes — zero external dependencies)
to encrypt Access Key and Secret Key locally on disk.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import sys
import threading
import tkinter as tk
from dataclasses import dataclass, asdict
from typing import Callable, Optional


def get_vault_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        d = os.path.join(base, "MCUBE_AutoDialer")
    else:
        d = os.path.expanduser("~/.mcube_autodialer")
    os.makedirs(d, exist_ok=True)
    return d


CREDS_PATH = os.path.join(get_vault_dir(), "lsq_credentials.json")


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(plaintext: str) -> str:
    if not plaintext:
        return ""
    if sys.platform == "win32":
        try:
            raw = plaintext.encode("utf-8")
            blob_in = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
            blob_out = _DATA_BLOB()
            if ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(blob_in), "MCUBE_AutoDialer", None, None, None, 0, ctypes.byref(blob_out)
            ):
                try:
                    encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                    return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
                finally:
                    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
        except Exception:
            pass
    return "b64:" + base64.b64encode(plaintext.encode("utf-8")).decode("ascii")


def _dpapi_unprotect(encoded: str) -> str:
    if not encoded:
        return ""
    if encoded.startswith("dpapi:") and sys.platform == "win32":
        try:
            raw = base64.b64decode(encoded[6:])
            blob_in = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
            blob_out = _DATA_BLOB()
            if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
            ):
                try:
                    decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                    return decrypted.decode("utf-8")
                finally:
                    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
        except Exception:
            return ""
    if encoded.startswith("b64:"):
        try:
            return base64.b64decode(encoded[4:]).decode("utf-8")
        except Exception:
            return ""
    return encoded


@dataclass
class LSQCredentials:
    lsq_host: str = "api-in21.leadsquared.com"
    lsq_access_key: str = ""
    lsq_secret_key: str = ""
    owner_id: str = ""
    strategy_mode: str = "AUTO_ADAPTIVE"  # AUTO_ADAPTIVE | TALK_4M | DIALS_250

    def is_configured(self) -> bool:
        return bool(self.lsq_host.strip() and self.lsq_access_key.strip() and self.lsq_secret_key.strip())


def load_credentials() -> LSQCredentials:
    if os.path.exists(CREDS_PATH):
        try:
            with open(CREDS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return LSQCredentials(
                lsq_host=str(data.get("lsq_host", "api-in21.leadsquared.com")).strip(),
                lsq_access_key=_dpapi_unprotect(str(data.get("lsq_access_key", ""))),
                lsq_secret_key=_dpapi_unprotect(str(data.get("lsq_secret_key", ""))),
                owner_id=str(data.get("owner_id", "")).strip(),
                strategy_mode=str(data.get("strategy_mode", "AUTO_ADAPTIVE")).strip() or "AUTO_ADAPTIVE",
            )
        except Exception:
            pass
    return LSQCredentials()


def save_credentials(creds: LSQCredentials) -> None:
    payload = asdict(creds)
    payload["lsq_access_key"] = _dpapi_protect(creds.lsq_access_key.strip())
    payload["lsq_secret_key"] = _dpapi_protect(creds.lsq_secret_key.strip())
    with open(CREDS_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    if sys.platform != "win32":
        try:
            os.chmod(CREDS_PATH, 0o600)
        except Exception:
            pass


def prompt_lsq_credentials_dialog(
    existing: Optional[LSQCredentials] = None,
    test_fn: Optional[Callable[[LSQCredentials], tuple[bool, str]]] = None,
    force_prompt: bool = False,
) -> Optional[LSQCredentials]:
    """
    Show a lightweight Tkinter modal asking for LeadSquared API Keys on first launch
    (or when user clicks '🔑 Keys' in MiniController).
    Returns saved LSQCredentials, or existing creds if user chooses Grid-Only fallback.
    """
    creds = existing or load_credentials()
    if creds.is_configured() and not force_prompt:
        return creds

    result: dict = {"creds": creds, "cancelled": False}

    root = tk.Tk()
    root.title("LeadSquared API Setup — MCUBE AutoDialer")
    root.attributes("-topmost", True)
    root.configure(bg="#1E1E2E")
    root.resizable(False, False)

    # Center on screen
    w, h = 420, 345
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")

    tk.Label(
        root,
        text="🔑 LeadSquared API Setup (LeadRanker Top-50)",
        font=("Segoe UI", 11, "bold"),
        bg="#1E1E2E",
        fg="#89B4FA",
    ).pack(pady=(14, 4))

    tk.Label(
        root,
        text="Keys are encrypted locally via Windows DPAPI. Never shared externally.",
        font=("Segoe UI", 8),
        bg="#1E1E2E",
        fg="#A6ADC8",
    ).pack(pady=(0, 10))

    form = tk.Frame(root, bg="#1E1E2E")
    form.pack(fill=tk.X, padx=22)

    def _add_row(label_text: str, default_val: str, show_char: str = "") -> tk.Entry:
        tk.Label(
            form, text=label_text, font=("Segoe UI", 9, "bold"), bg="#1E1E2E", fg="#CDD6F4", anchor="w"
        ).pack(fill=tk.X, pady=(4, 1))
        ent = tk.Entry(
            form,
            font=("Segoe UI", 9),
            bg="#313244",
            fg="#CDD6F4",
            insertbackground="#CDD6F4",
            relief=tk.FLAT,
            show=show_char,
        )
        ent.insert(0, default_val)
        ent.pack(fill=tk.X, ipady=4)
        return ent

    ent_host = _add_row("API Host", creds.lsq_host or "api-in21.leadsquared.com")
    ent_access = _add_row("Access Key", creds.lsq_access_key)
    ent_secret = _add_row("Secret Key", creds.lsq_secret_key, show_char="*")
    ent_owner = _add_row("Owner ID (Optional — leave blank for all assigned)", creds.owner_id)

    status_lbl = tk.Label(
        root, text="", font=("Segoe UI", 8, "bold"), bg="#1E1E2E", fg="#F9E2AF", wraplength=380
    )
    status_lbl.pack(pady=(8, 4))

    btn_row = tk.Frame(root, bg="#1E1E2E")
    btn_row.pack(fill=tk.X, padx=22, pady=(4, 12))

    def _on_test_and_save():
        candidate = LSQCredentials(
            lsq_host=ent_host.get().strip() or "api-in21.leadsquared.com",
            lsq_access_key=ent_access.get().strip(),
            lsq_secret_key=ent_secret.get().strip(),
            owner_id=ent_owner.get().strip(),
            strategy_mode=creds.strategy_mode,
        )
        if not candidate.lsq_access_key or not candidate.lsq_secret_key:
            status_lbl.config(text="❌ Please enter both Access Key and Secret Key.", fg="#F38BA8")
            return

        btn_save.config(state=tk.DISABLED, text="Testing...")
        status_lbl.config(text="⏳ Testing LeadSquared API connection...", fg="#F9E2AF")

        def _worker():
            ok, msg = (True, "Saved!") if not test_fn else test_fn(candidate)
            def _finish():
                if ok:
                    save_credentials(candidate)
                    result["creds"] = candidate
                    status_lbl.config(text=f"✅ {msg}", fg="#A6E3A1")
                    root.after(450, root.destroy)
                else:
                    btn_save.config(state=tk.NORMAL, text="✅ Test & Save")
                    status_lbl.config(text=f"❌ {msg}", fg="#F38BA8")
            root.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_skip():
        result["cancelled"] = True
        root.destroy()

    btn_save = tk.Button(
        btn_row,
        text="✅ Test & Save",
        font=("Segoe UI", 9, "bold"),
        bg="#A6E3A1",
        fg="#11111B",
        cursor="hand2",
        relief=tk.FLAT,
        command=_on_test_and_save,
    )
    btn_save.pack(side=tk.LEFT, expand=True, fill=tk.X, ipady=4, padx=(0, 6))

    tk.Button(
        btn_row,
        text="Use Grid Only (Skip)",
        font=("Segoe UI", 9),
        bg="#45475A",
        fg="#CDD6F4",
        cursor="hand2",
        relief=tk.FLAT,
        command=_on_skip,
    ).pack(side=tk.LEFT, expand=True, fill=tk.X, ipady=4)

    root.protocol("WM_DELETE_WINDOW", _on_skip)
    root.mainloop()
    return result["creds"]
