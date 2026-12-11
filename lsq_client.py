"""
Lightweight Async LeadSquared REST Client + Sliding-Window Rate Limiter
=======================================================================
Zero external HTTP dependencies (uses Python stdlib urllib + asyncio.to_thread)
to keep the PyInstaller executable ultra-lean on low-spec systems.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from lsq_auth import LSQCredentials


LEAD_RETRIEVE_COLUMNS = (
    "ProspectID,FirstName,mx_First_Name_Custom,Phone,OwnerId,ProspectStage,"
    "mx_Custom_4,mx_Custom_12,CreatedOn,LeadLastModifiedOn,mx_User_Target,"
    "mx_Grade,mx_Board,mx_Stream,mx_City,mx_State,mx_Channel_Source,"
    "ProspectActivityName_Max,ProspectActivityDate_Max,Notes"
)


class AsyncRateLimiter:
    """Sliding-window + bounded-concurrency limiter with 429 cooldowns."""

    def __init__(self, max_per_minute: int = 45, max_concurrency: int = 3) -> None:
        self.max_per_minute = max_per_minute
        self._sem = asyncio.Semaphore(max_concurrency)
        self._timestamps: Deque[float] = deque()
        self._lock = asyncio.Lock()
        self._cooldown_until: float = 0.0

    async def notify_rate_limit(self, wait_seconds: float) -> None:
        async with self._lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait_seconds)

    async def acquire(self) -> None:
        await self._sem.acquire()
        try:
            while True:
                async with self._lock:
                    now = time.monotonic()
                    if now < self._cooldown_until:
                        sleep_for = self._cooldown_until - now
                    else:
                        while self._timestamps and (now - self._timestamps[0]) >= 60.0:
                            self._timestamps.popleft()
                        if len(self._timestamps) < self.max_per_minute:
                            self._timestamps.append(now)
                            return
                        sleep_for = max(0.05, 60.0 - (now - self._timestamps[0]))
                await asyncio.sleep(sleep_for)
        except Exception:
            self._sem.release()
            raise

    def release(self) -> None:
        self._sem.release()

    async def __aenter__(self) -> "AsyncRateLimiter":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


def _sync_http_request(
    method: str, url: str, body: Optional[Any] = None, timeout: float = 20.0
) -> Tuple[int, Dict[str, str], str]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return resp.status, resp_headers, text
    except urllib.error.HTTPError as e:
        resp_headers = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        text = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
        return e.code, resp_headers, text


class LeadSquaredClient:
    """Async LeadSquared REST client with exponential backoff & 429 protection."""

    def __init__(self, creds: LSQCredentials) -> None:
        self.creds = creds
        self.limiter = AsyncRateLimiter(max_per_minute=90, max_concurrency=5)

    def update_credentials(self, creds: LSQCredentials) -> None:
        self.creds = creds

    def _build_url(self, path: str, params: Optional[Dict[str, Any]] = None) -> str:
        host = self.creds.lsq_host.strip().rstrip("/")
        if not host.startswith("http"):
            host = f"https://{host}"
        query = {
            "accessKey": self.creds.lsq_access_key.strip(),
            "secretKey": self.creds.lsq_secret_key.strip(),
        }
        if params:
            query.update(params)
        qs = urllib.parse.urlencode(query)
        return f"{host}/v2/{path.lstrip('/')}?{qs}"

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        max_retries: int = 3,
    ) -> Any:
        url = self._build_url(path, params)
        for attempt in range(max_retries + 1):
            async with self.limiter:
                try:
                    status, headers, text = await asyncio.to_thread(_sync_http_request, method, url, json_body, 20.0)
                except Exception as exc:
                    if attempt >= max_retries:
                        raise RuntimeError(f"LSQ network error on {path}: {exc}") from exc
                    await asyncio.sleep(min(20.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                    continue

            if status == 429:
                try:
                    wait_s = float(headers.get("retry-after") or (2 ** attempt) * 5.0)
                except ValueError:
                    wait_s = (2 ** attempt) * 5.0
                wait_s = min(90.0, wait_s + random.uniform(0.5, 2.0))
                await self.limiter.notify_rate_limit(wait_s)
                if attempt >= max_retries:
                    raise RuntimeError(f"LSQ 429 rate limit exhausted on {path}")
                await asyncio.sleep(wait_s)
                continue

            if status >= 500:
                if attempt >= max_retries:
                    raise RuntimeError(f"LSQ {status} server error on {path}")
                await asyncio.sleep(min(30.0, (2 ** attempt) * 2.0 + random.uniform(0.2, 1.0)))
                continue

            if status >= 400:
                detail = text.strip()
                try:
                    err_json = json.loads(text)
                    detail = err_json.get("ExceptionMessage") or err_json.get("Message") or detail
                except Exception:
                    pass
                raise RuntimeError(f"LSQ {status} on {path}: {detail[:180]}")

            if not text.strip():
                return {}
            return json.loads(text)

        raise RuntimeError(f"Exhausted retries for {path}")

    def test_connection_sync(self, creds: Optional[LSQCredentials] = None) -> Tuple[bool, str]:
        """Blocking connection test for the Tkinter login modal."""
        target = creds or self.creds
        host = target.lsq_host.strip().rstrip("/")
        if not host.startswith("http"):
            host = f"https://{host}"
        qs = urllib.parse.urlencode({
            "accessKey": target.lsq_access_key.strip(),
            "secretKey": target.lsq_secret_key.strip(),
        })
        url = f"{host}/v2/LeadManagement.svc/Leads.Get?{qs}"
        since_str = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        payload = {
            "Parameter": {"LookupName": "LeadLastModifiedOn", "LookupValue": since_str, "SqlOperator": ">="},
            "Columns": {"Include_CSV": "ProspectID,FirstName"},
            "Paging": {"PageIndex": 1, "PageSize": 1},
        }
        try:
            status, _, text = _sync_http_request("POST", url, payload, timeout=12.0)
            if 200 <= status < 300:
                return True, "LeadSquared API connected!"
            try:
                err = json.loads(text)
                msg = err.get("ExceptionMessage") or err.get("Message") or text[:120]
            except Exception:
                msg = text[:120]
            return False, f"HTTP {status}: {msg}"
        except Exception as e:
            return False, f"Connection failed: {e}"

    async def fetch_leads(
        self,
        lookback_days: int = 30,
        page_size: int = 100,
        max_pages: int = 8,
    ) -> List[Dict[str, Any]]:
        """Fetch recent leads (capped at 800 leads/cycle to keep low-spec memory lean)."""
        since_dt = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        since_str = since_dt.strftime("%Y-%m-%d %H:%M:%S")

        all_leads: List[Dict[str, Any]] = []
        owner_id = self.creds.owner_id.strip()

        for page_index in range(1, max_pages + 1):
            payload: Dict[str, Any] = {
                "Parameter": {
                    "LookupName": "LeadLastModifiedOn",
                    "LookupValue": since_str,
                    "SqlOperator": ">=",
                },
                "Columns": {"Include_CSV": LEAD_RETRIEVE_COLUMNS},
                "Sorting": {"ColumnName": "LeadLastModifiedOn", "Direction": 1},
                "Paging": {"PageIndex": page_index, "PageSize": page_size},
            }
            if owner_id:
                payload["SearchParameters"] = {
                    "ListType": "AND",
                    "Conditions": [
                        {"LookupName": "OwnerId", "LookupValue": owner_id, "SqlOperator": "="},
                    ],
                }

            data = await self._request("POST", "LeadManagement.svc/Leads.Get", json_body=payload)
            batch = data if isinstance(data, list) else (data.get("Leads") or [])
            if not batch:
                break
            all_leads.extend(batch)
            if len(batch) < page_size:
                break

        return all_leads

    async def fetch_lead_activities(self, prospect_id: str, max_items: int = 40) -> List[Dict[str, Any]]:
        """Fetch recent activities for a single lead via ProspectActivity.svc/Retrieve."""
        payload = {
            "Parameter": {"ProspectId": prospect_id},
            "Paging": {"PageIndex": 1, "PageSize": max_items},
        }
        data = await self._request(
            "POST",
            "ProspectActivity.svc/Retrieve",
            params={"leadId": prospect_id},
            json_body=payload,
        )
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("ProspectActivities") or data.get("Activities") or data.get("Data") or []
        return []

    async def fetch_lead_opportunities(self, prospect_id: str) -> List[Dict[str, Any]]:
        """Fetch Opportunities (EventCode 12000) for a Lead via GetOpportunitiesOfLead."""
        payload = {
            "Paging": {"PageIndex": 1, "PageSize": 10},
            "Sorting": {"ColumnName": "ModifiedOn", "Direction": "1"},
        }
        data = await self._request(
            "POST",
            "OpportunityManagement.svc/GetOpportunitiesOfLead",
            params={"leadId": prospect_id, "opportunityType": "12000"},
            json_body=payload,
        )
        if isinstance(data, dict):
            return data.get("List") or []
        if isinstance(data, list):
            return data
        return []

    async def create_lead_note(self, prospect_id: str, note: str) -> bool:
        """Create a LeadSquared Note on a Lead (best-effort, returns True on success)."""
        if not prospect_id or not note or not self.creds.is_configured():
            return False
        try:
            await self._request(
                "POST",
                "LeadManagement.svc/CreateNote",
                json_body={"RelatedProspectId": prospect_id, "Note": note[:2000]},
                max_retries=1,
            )
            return True
        except Exception:
            return False
