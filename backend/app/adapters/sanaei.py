"""
3x-ui / Sanaei adapter — per official docs.sanaei.dev

Auth:
  Authorization: Bearer <API Token>   (Settings → Security → API Token)
  Optional session cookie via username/password as fallback.

Note: without X-Requested-With, invalid tokens often look like HTTP 404.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
import uuid as uuid_lib
from typing import Any

import httpx

from app.adapters.base import AdapterResult, BasePanelAdapter, UserPayload, coerce_unix_ts
from app.adapters.http_utils import (
    acquire_shared_client,
    err_msg,
    invalidate_shared_client,
    ok_json,
)

logger = logging.getLogger("astra.sanaei")

# Process-wide inbound list cache — get_usage fallback was re-fetching the full
# list per email and drowning the Worker HTTP pool on panel 35.
_INBOUNDS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_INBOUNDS_TTL = 90.0
# Lightweight catalog of existing inbound IDs per panel so deleted/stale
# inbound IDs in group or panel configs do not break create_user.
_LIVE_INBOUND_IDS_CACHE: dict[str, tuple[float, list[int]]] = {}
_LIVE_INBOUND_IDS_TTL = 90.0
_LIVE_INBOUND_IDS_EMPTY_TTL = 15.0

_MISSING_INBOUND_ID_RE = re.compile(
    r"\binbound\s*#?\s*(\d+)\b[^.\n]*(?:record\s+not\s+found|not\s+found|does\s+not\s+exist|doesn'?t\s+exist)",
    flags=re.I,
)
_GROUP_SCOPED_EMAIL_RE = re.compile(r"_g\d+(?:_[a-z0-9]+)?$", flags=re.I)
_AUTH_ERR_HINTS = (
    "unauthorized",
    "invalid token",
    "token",
    "not permitted",
    "permission",
    "forbidden",
    "login",
    "session",
    "csrf",
    "scope",
)


def _normalize_inbound_ids(raw: Any) -> list[int]:
    """Deduplicate positive inbound IDs while preserving configured order."""
    if not raw:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[int] = []
    seen: set[int] = set()
    for item in items:
        try:
            iid = int(item)
        except (TypeError, ValueError):
            continue
        if iid > 0 and iid not in seen:
            seen.add(iid)
            out.append(iid)
    return out


def _parse_missing_inbound_id(text: str | None) -> int | None:
    m = _MISSING_INBOUND_ID_RE.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _is_missing_inbound_err(text: str | None) -> bool:
    if _parse_missing_inbound_id(text) is not None:
        return True
    low = (text or "").lower()
    if "inbound" in low or "اینباند" in low:
        return any(
            h in low
            for h in (
                "record not found",
                "not found",
                "does not exist",
                "doesn't exist",
                "وجود ندارد",
                "وجود ندارند",
                "پیدا نشد",
            )
        )
    return False


def _is_record_not_found_err(text: str | None) -> bool:
    """True for missing client record (never for missing inbound)."""
    if _is_missing_inbound_err(text):
        return False
    low = (text or "").lower()
    return any(
        h in low
        for h in (
            "record not found",
            "client not found",
            "user not found",
            "does not exist",
            "doesn't exist",
        )
    )


def _positive_int(raw: Any) -> int:
    try:
        v = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def _email_candidates(raw: str | None) -> list[str]:
    """Exact email first, then lowercase once (3x-ui traffic/update URLs are case-sensitive)."""
    email = (raw or "").strip()
    if not email:
        return []
    low = email.lower()
    return [email] if low == email else [email, low]


def _client_stat_counter_key(
    stat: dict[str, Any],
    *,
    parent_ib_key: str,
    stat_idx: int,
    email_low: str,
) -> tuple[Any, ...]:
    """Unique identity of a 3x-ui ClientTraffic row across inbounds.

    Modern 3x-ui attaches the same global ClientTraffic row (identical positive
    ``id`` and ``inboundId``) to every inbound the client belongs to, so keying
    by ``stat['id']`` counts that shared counter once. Separate per-inbound
    client rows have distinct ``id`` (or distinct ``inboundId`` when ``id`` is
    omitted) and are all summed.
    """
    sid = _positive_int(stat.get("id"))
    if sid > 0:
        return ("stat_id", sid, email_low)
    stat_ib = _positive_int(stat.get("inboundId"))
    if stat_ib > 0:
        suuid = str(stat.get("uuid") or "").strip().lower()
        return ("stat_ib", stat_ib, email_low, suuid)
    return ("parent_ib_stat", parent_ib_key, stat_idx, email_low)


def _extract_sanaei_inbounds_usage(
    inbounds: list[dict[str, Any]] | None,
    *,
    target_email_low: str | None = None,
    lowercase_keys: bool = True,
) -> tuple[dict[str, int], dict[str, list[dict[str, Any]]]]:
    """Aggregate Sanaei/3x-ui usage across inbounds without double-counting shared rows.

    - Global multi-inbound clients repeat the same ``clientStats`` row (same
      ``stat['id']``) in every inbound → counted once.
    - Separate configs/traffic rows for the same email (different ``stat['id']``
      or distinct legacy per-inbound counters) → all summed.
    """
    totals: dict[str, int] = {}
    canonical_key: dict[str, str] = {}
    raw_records: dict[str, list[dict[str, Any]]] = {}
    seen_counters: set[tuple[Any, ...]] = set()
    covered_ib_emails: set[tuple[str, str]] = set()
    emails_with_stats: set[str] = set()

    for ib_idx, inbound in enumerate(inbounds or []):
        if not isinstance(inbound, dict):
            continue
        ib_id = _positive_int(inbound.get("id"))
        parent_ib_key = f"id:{ib_id}" if ib_id > 0 else f"idx:{ib_idx}"

        stats = inbound.get("clientStats") or []
        if isinstance(stats, list):
            for stat_idx, stat in enumerate(stats):
                if not isinstance(stat, dict):
                    continue
                email_raw = str(stat.get("email") or "").strip()
                if not email_raw:
                    continue
                email_low = email_raw.lower()
                if target_email_low is not None and email_low != target_email_low:
                    continue
                key = email_low if lowercase_keys else canonical_key.setdefault(email_low, email_raw)
                covered_ib_emails.add((parent_ib_key, email_low))
                emails_with_stats.add(email_low)
                ckey = _client_stat_counter_key(
                    stat,
                    parent_ib_key=parent_ib_key,
                    stat_idx=stat_idx,
                    email_low=email_low,
                )
                if ckey in seen_counters:
                    continue
                seen_counters.add(ckey)
                got = max(0, int(stat.get("up") or 0) + int(stat.get("down") or 0))
                totals[key] = int(totals.get(key) or 0) + got
                raw_records.setdefault(email_low, []).append(stat)

        settings_raw = inbound.get("settings")
        settings: Any = settings_raw
        if isinstance(settings_raw, str):
            try:
                settings = json.loads(settings_raw)
            except Exception:  # noqa: BLE001
                settings = {}
        if not isinstance(settings, dict):
            continue
        for c_idx, client in enumerate(settings.get("clients") or []):
            if not isinstance(client, dict):
                continue
            email_raw = str(client.get("email") or "").strip()
            if not email_raw:
                continue
            email_low = email_raw.lower()
            if target_email_low is not None and email_low != target_email_low:
                continue
            if (parent_ib_key, email_low) in covered_ib_emails:
                continue
            key = email_low if lowercase_keys else canonical_key.setdefault(email_low, email_raw)
            up = client.get("up")
            down = client.get("down")
            if up is None and down is None:
                if email_low not in emails_with_stats:
                    totals.setdefault(key, 0)
                    raw_records.setdefault(email_low, []).append(client)
                continue
            cid = str(client.get("id") or client.get("password") or c_idx).strip().lower()
            ckey = ("settings_client", parent_ib_key, cid, email_low)
            if ckey in seen_counters:
                continue
            seen_counters.add(ckey)
            got = max(0, int(up or 0) + int(down or 0))
            totals[key] = int(totals.get(key) or 0) + got
            raw_records.setdefault(email_low, []).append(client)

    return totals, raw_records


def sanaei_inbounds_usage_map(
    inbounds: list[dict[str, Any]] | None,
    *,
    lowercase_keys: bool = True,
) -> dict[str, int]:
    """Return ``email -> used_bytes`` from Sanaei ``inbounds/list`` with dedupe."""
    totals, _ = _extract_sanaei_inbounds_usage(
        inbounds,
        target_email_low=None,
        lowercase_keys=lowercase_keys,
    )
    return totals


def sanaei_email_usage_from_inbounds(
    inbounds: list[dict[str, Any]] | None,
    email: str,
) -> tuple[int | None, Any]:
    """Return ``(used_bytes, raw_obj)`` for one email from Sanaei ``inbounds/list``."""
    email_low = (email or "").strip().lower()
    if not email_low:
        return None, None
    totals, raw_records = _extract_sanaei_inbounds_usage(
        inbounds,
        target_email_low=email_low,
        lowercase_keys=True,
    )
    if email_low not in totals:
        return None, None
    recs = raw_records.get(email_low) or []
    raw_obj: Any = recs[0] if len(recs) == 1 else (recs or None)
    return int(totals[email_low]), raw_obj


def _is_json_business_error(resp: httpx.Response) -> bool:
    """True when 3x-ui authenticated the request and returned a JSON logic error."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(body, dict) or body.get("success") is not False:
        return False
    msg = str(body.get("msg") or body.get("error") or "").strip()
    if not msg:
        return False
    low = msg.lower()
    if any(h in low for h in _AUTH_ERR_HINTS):
        return False
    return True


def _clean_token(raw: str | None) -> str:
    t = (raw or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    return t


def _exc_text(exc: BaseException) -> str:
    """httpx ConnectError/Timeout often stringify to '' — never return empty."""
    parts: list[str] = []
    s = str(exc).strip()
    parts.append(s if s else type(exc).__name__)
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if cause is not None and cause is not exc:
        cs = str(cause).strip() or type(cause).__name__
        if cs and cs not in parts[0]:
            parts.append(cs)
    return ": ".join(parts)[:400]


class SanaeiAdapter(BasePanelAdapter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._client = None
        self._cookies = None
        self._csrf: str | None = None
        self._session_ok = False

    def _token(self) -> str:
        return _clean_token(self.api_token)

    def _require_token(self) -> str:
        token = self._token()
        if not token:
            raise RuntimeError(
                "برای سنایی (3x-ui) API Token الزامی است — از Settings → Security → API Token کپی کنید"
            )
        return token

    async def _get_client(self):
        if self._client is None or getattr(self._client, "is_closed", False):
            # Shared pool; heavy inbound payloads need a long read window.
            # Flaky tunnel panels need >2s connect (default make_client floor).
            self._client = await acquire_shared_client(
                self.base_url,
                self.meta.get("verify_ssl", False),
                timeout=180.0,
                xhr=True,
            )
            try:
                # Bump connect budget on the shared client for this panel.
                self._client.timeout = httpx.Timeout(180.0, connect=8.0)
            except Exception:  # noqa: BLE001
                pass
        return self._client

    async def _curl_json(
        self,
        path: str,
        *,
        max_time: int = 120,
        method: str = "GET",
        json_body: dict[str, Any] | list[Any] | None = None,
    ) -> tuple[bool, Any, int]:
        """
        Fallback via curl — httpx often SSL/connect-timeouts on flaky 3x-ui
        tunnels while curl -4 -k still completes.
        """
        token = self._token()
        if not token:
            return False, {"msg": "API Token لازم است"}, 0
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        method_u = (method or "GET").upper()
        cmd = [
            "curl",
            "-4",
            "-k",
            "-sS",
            "-L",
            "--connect-timeout",
            "8",
            "--max-time",
            str(max(5, int(max_time))),
            "-H",
            f"Authorization: Bearer {token}",
            "-H",
            "X-Requested-With: XMLHttpRequest",
            "-H",
            "Accept: application/json",
            "-w",
            "\n__HTTP_STATUS__:%{http_code}",
        ]
        if method_u != "GET":
            cmd.extend(["-X", method_u])
        if json_body is not None:
            cmd.extend(
                [
                    "-H",
                    "Content-Type: application/json",
                    "--data-binary",
                    json.dumps(json_body, ensure_ascii=False),
                ]
            )
        cmd.append(url)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(), timeout=max_time + 15
            )
        except asyncio.TimeoutError:
            return False, {"msg": f"curl timeout بعد از {max_time}s"}, 0
        except FileNotFoundError:
            return False, {"msg": "curl روی سرور نصب نیست"}, 0

        raw = (out_b or b"").decode("utf-8", errors="replace")
        err = (err_b or b"").decode("utf-8", errors="replace")
        status = 0
        body = raw
        if "__HTTP_STATUS__:" in raw:
            body, _, tail = raw.rpartition("__HTTP_STATUS__:")
            try:
                status = int(tail.strip().splitlines()[0].strip())
            except ValueError:
                status = 0
            body = body.rstrip("\n")
        if proc.returncode not in (0, None) and status == 0:
            return False, {"msg": (err or raw or "curl failed")[:400]}, status
        try:
            data = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return False, {"text": body[:300], "msg": "پاسخ JSON نبود"}, status or 200
        if status >= 400:
            return False, data if isinstance(data, dict) else {"data": data}, status
        if isinstance(data, dict) and data.get("success") is False:
            return False, data, status or 200
        return True, data, status or 200

    async def close(self) -> None:
        # Drop local handle only — pooled client stays for other adapters.
        self._client = None

    async def _reset_client(self) -> None:
        self._client = None
        await invalidate_shared_client(
            self.base_url,
            self.meta.get("verify_ssl", False),
            xhr=True,
        )

    def _auth_headers(self, *, with_bearer: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        }
        if with_bearer:
            headers["Authorization"] = f"Bearer {self._require_token()}"
        if self._csrf:
            headers["X-CSRF-Token"] = str(self._csrf)
        return headers

    async def _cookie_login(self) -> None:
        """Session login (username/password) — fallback when Bearer fails."""
        if not self.username or not self.password:
            raise RuntimeError("نام کاربری/رمز پنل برای لاگین سشن لازم است")
        client = await self._get_client()
        self._csrf = None

        for csrf_path in ("csrf-token", "getCSRFToken", "/csrf-token", "/getCSRFToken"):
            try:
                csrf_resp = await client.get(csrf_path.lstrip("/"))
                if csrf_resp.status_code == 200:
                    data = csrf_resp.json()
                    tok = data.get("obj") or data.get("csrf") or data.get("token") or ""
                    if isinstance(tok, dict):
                        tok = tok.get("token") or ""
                    if tok:
                        self._csrf = str(tok)
                        break
            except Exception:
                continue

        headers: dict[str, str] = {
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        }
        if self._csrf:
            headers["X-CSRF-Token"] = str(self._csrf)

        body = {"username": self.username, "password": self.password}
        resp = await client.post("login", json=body, headers=headers)
        ok, data = ok_json(resp)
        if not ok:
            resp = await client.post("login", data=body, headers=headers)
            ok, data = ok_json(resp)
        self._cookies = resp.cookies
        if not ok:
            raise RuntimeError(err_msg(data, "لاگین سنایی ناموفق — یوزر/پسورد را چک کنید"))
        self._session_ok = True

    async def _request(self, method: str, path: str, **kwargs: Any):
        client = await self._get_client()
        path = path.lstrip("/")
        headers = {**self._auth_headers(with_bearer=bool(self._token())), **kwargs.pop("headers", {})}
        cookies = kwargs.pop("cookies", self._cookies)

        # Prefer Bearer when token exists
        if self._token():
            try:
                resp = await client.request(method, path, headers=headers, cookies=cookies, **kwargs)
            except Exception as exc:  # noqa: BLE001 — SSL/reset on flaky 3x-ui
                raise RuntimeError(f"sanaei request failed: {_exc_text(exc)}") from exc
            if resp.status_code in (200, 201) or (
                resp.status_code < 400 and resp.headers.get("content-type", "").startswith("application/json")
            ):
                # still may be success:false
                return resp
            if resp.status_code not in (401, 403, 404):
                return resp
            # Valid JSON business 404 (e.g. record/inbound not found) proves auth worked.
            if resp.status_code == 404 and _is_json_business_error(resp):
                return resp
            # 401/403/404 → try session if we have password
            if self.username and self.password:
                try:
                    await self._cookie_login()
                except Exception:
                    return resp
                headers = self._auth_headers(with_bearer=True)
                try:
                    return await client.request(
                        method, path, headers=headers, cookies=self._cookies, **kwargs
                    )
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f"sanaei request failed: {_exc_text(exc)}") from exc
            return resp

        # Token-less: session only
        if not self._session_ok:
            try:
                await self._cookie_login()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"sanaei login failed: {_exc_text(exc)}") from exc
        headers = self._auth_headers(with_bearer=False)
        try:
            return await client.request(method, path, headers=headers, cookies=self._cookies, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"sanaei request failed: {_exc_text(exc)}") from exc

    def _client_payload(self, payload: UserPayload) -> dict[str, Any]:
        email = payload.username
        sub_id = payload.config.get("sub_id") or secrets.token_hex(8)
        client_uuid = payload.uuid or str(uuid_lib.uuid4())
        # 3x-ui «Start after first use»: negative expiryTime is duration in ms.
        # First traffic converts it to now+|duration| on the panel.
        expiry_ms = int(payload.expire * 1000) if payload.expire else 0
        if (payload.status or "") == "on_hold":
            try:
                hold_dur = int((payload.config or {}).get("on_hold_expire_duration") or 0)
            except (TypeError, ValueError):
                hold_dur = 0
            expiry_ms = -hold_dur * 1000 if hold_dur > 0 else 0
        tg = payload.config.get("tg_id", 0)
        try:
            tg_id = int(tg) if tg not in (None, "") else 0
        except (TypeError, ValueError):
            tg_id = 0
        return {
            "email": email,
            "id": client_uuid,
            "subId": sub_id,
            "totalGB": int(payload.data_limit or 0),
            "expiryTime": expiry_ms,
            "enable": payload.status in ("active", "on_hold"),
            "tgId": tg_id,
            "limitIp": int(payload.config.get("limit_ip", 0) or 0),
            "flow": payload.config.get("flow", "") or "",
            "comment": payload.note or "",
        }

    def _explain_fail(self, resp, data: Any) -> str:
        code = getattr(resp, "status_code", None)
        base = self.base_url.rstrip("/")
        hint = err_msg(data, f"HTTP {code}")
        if code == 401:
            return (
                f"{hint} — API Token اشتباه/غیرفعال است یا یوزرپسورد غلط است. "
                "از Settings → Security → API Token یک توکن جدید بسازید."
            )
        if code == 403:
            return f"{hint} — توکن مجوز این مسیر را ندارد (scope)."
        if code == 404:
            if isinstance(data, dict) and (data.get("msg") or data.get("detail") or data.get("error")):
                return hint if "404" in hint else f"{hint} (HTTP 404)"
            return (
                f"مسیر API پیدا نشد (HTTP 404). آدرس پایه باید شامل webBasePath باشد "
                f"(مثلاً {base} و API می‌شود {base}/panel/api/...). "
                "اگر آدرس درست است، معمولاً API Token اشتباه است — سنایی توکن بد را هم 404 می‌دهد. "
                "توکن را دوباره از پنل کپی کنید."
            )
        return hint

    @staticmethod
    def _coerce_port(raw: Any) -> int | None:
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _parse_inbounds_obj(self, data: Any) -> list[dict[str, Any]]:
        obj = data.get("obj") if isinstance(data, dict) else data
        if not isinstance(obj, list):
            return []
        out: list[dict[str, Any]] = []
        for item in obj:
            if not isinstance(item, dict) or "id" not in item:
                continue
            try:
                iid = int(item["id"])
            except (TypeError, ValueError):
                continue
            remark = item.get("remark") or item.get("tag") or ""
            if not isinstance(remark, str):
                remark = str(remark)
            protocol = item.get("protocol") or ""
            if not isinstance(protocol, str):
                protocol = str(protocol)
            out.append(
                {
                    "id": iid,
                    "remark": remark,
                    "protocol": protocol,
                    "port": self._coerce_port(item.get("port")),
                    "enable": bool(item.get("enable", True)),
                }
            )
        return out

    async def list_inbounds(self) -> list[dict[str, Any]]:
        if not self._token() and not (self.username and self.password):
            self._require_token()

        paths = (
            "panel/api/inbounds/list/slim",
            "panel/api/inbounds/list",
        )
        errors: list[str] = []

        # 1) httpx — slim first (short), then full (long read)
        for path in paths:
            try:
                resp = await self._request("GET", path)
                ok, data = ok_json(resp)
                if not ok:
                    errors.append(f"{path}: {err_msg(data, f'HTTP {resp.status_code}')}")
                    continue
                rows = self._parse_inbounds_obj(data)
                if rows:
                    self._record_live_inbound_ids(rows)
                    return rows
                if path.endswith("/slim"):
                    errors.append(f"{path}: لیست خالی")
                    continue
                return rows
            except httpx.TimeoutException as exc:
                logger.warning("sanaei httpx timeout on %s: %s", path, exc)
                errors.append(f"{path}: ReadTimeout (httpx)")
                continue
            except httpx.HTTPError as exc:
                logger.warning("sanaei httpx error on %s: %s", path, exc)
                errors.append(f"{path}: {exc}")
                continue

        # 2) curl fallback (often OK through Cloudflare when httpx stalls)
        for path in paths:
            ok, data, status = await self._curl_json(
                path, max_time=90 if path.endswith("/slim") else 180
            )
            if not ok:
                errors.append(f"curl {path}: {err_msg(data, f'HTTP {status}')}")
                continue
            rows = self._parse_inbounds_obj(data)
            if rows:
                self._record_live_inbound_ids(rows)
                return rows
            if path.endswith("/list"):
                return rows

        detail = " | ".join(errors[-4:]) if errors else "unknown"
        raise RuntimeError(
            "دریافت اینباند از سنایی ناموفق (پاسخ سنگین/کند از سرور شما). "
            f"جزئیات: {detail[:500]}"
        )

    def _record_live_inbound_ids(self, rows: list[dict[str, Any]]) -> list[int]:
        ids = _normalize_inbound_ids([r.get("id") for r in rows if isinstance(r, dict)])
        if not ids:
            return []
        key = self._inbounds_cache_key()
        _LIVE_INBOUND_IDS_CACHE[key] = (time.monotonic(), ids)
        if len(_LIVE_INBOUND_IDS_CACHE) > 64:
            for old_k, _ in sorted(
                ((k, v[0]) for k, v in _LIVE_INBOUND_IDS_CACHE.items()),
                key=lambda kv: kv[1],
            )[:16]:
                _LIVE_INBOUND_IDS_CACHE.pop(old_k, None)
        return ids

    def _cached_live_inbound_ids(self, *, max_age: float = _LIVE_INBOUND_IDS_TTL) -> list[int] | None:
        hit = _LIVE_INBOUND_IDS_CACHE.get(self._inbounds_cache_key())
        if hit and (time.monotonic() - float(hit[0])) < float(max_age):
            return list(hit[1])
        return None

    async def _refresh_live_inbound_ids(self) -> list[int]:
        try:
            rows = await self.list_inbounds()
            return self._record_live_inbound_ids(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sanaei live inbound refresh failed: %s", _exc_text(exc))
            return []

    async def _list_inbound_ids(self) -> list[int]:
        configured = _normalize_inbound_ids((self.meta or {}).get("inbound_ids"))
        if configured:
            cached = self._cached_live_inbound_ids()
            if cached:
                valid = [iid for iid in configured if iid in cached]
                if valid:
                    return valid
            return configured
        return _normalize_inbound_ids([i["id"] for i in await self.list_inbounds()])

    async def test_connection(self) -> AdapterResult:
        """Light auth/alive probe — prefer cached ``server/status`` over fat lists.

        ``meta._probe_quick`` (تست کلی): race status+slim with short timeouts so
        heavy 3x-ui panels stop looking «کند» (~4–5s) while still connecting.
        Full ``/list`` + curl only on authoritative single-panel Test.
        """
        try:
            if not self._token() and not (self.username and self.password):
                return AdapterResult(
                    success=False,
                    error="API Token یا یوزر/رمز سنایی را وارد کنید",
                )
            quick = bool((self.meta or {}).get("_probe_quick"))
            # status is a 2s-cached snapshot on modern 3x-ui — cheapest proof.
            light = (
                "panel/api/server/status",
                "panel/api/inbounds/list/slim",
            )
            per = httpx.Timeout(2.0 if quick else 5.0, connect=1.3 if quick else 2.0)

            async def _try_path(path: str) -> AdapterResult | None:
                try:
                    resp = await self._request("GET", path, timeout=per)
                    ok, data = ok_json(resp)
                    if ok:
                        return AdapterResult(success=True, raw=data)
                    return AdapterResult(
                        success=False,
                        error=self._explain_fail(resp, data),
                        raw=data if isinstance(data, dict) else {},
                    )
                except httpx.TimeoutException:
                    logger.warning("sanaei test_connection timeout on %s", path)
                    return None
                except (httpx.HTTPError, RuntimeError, asyncio.TimeoutError) as exc:
                    logger.warning(
                        "sanaei test_connection error on %s: %s", path, exc
                    )
                    return None

            last_fail: AdapterResult | None = None
            if quick:
                tasks = [
                    asyncio.create_task(_try_path(p), name=f"sanaei-probe-{p}")
                    for p in light
                ]
                pending: set[asyncio.Task] = set(tasks)
                try:
                    while pending:
                        done, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        for finished in done:
                            try:
                                got = finished.result()
                            except Exception:  # noqa: BLE001
                                got = None
                            if got is not None and got.success:
                                for t in pending:
                                    t.cancel()
                                return got
                            if got is not None:
                                last_fail = got
                finally:
                    for t in pending:
                        t.cancel()
                if last_fail is not None:
                    return last_fail
                return AdapterResult(
                    success=False,
                    error="timeout یا عدم دسترسی به API سنایی",
                )

            # Authoritative Test: light paths, then full list, then short curl.
            for path in (*light, "panel/api/inbounds/list"):
                got = await _try_path(path)
                if got is not None and got.success:
                    return got
                if got is not None:
                    last_fail = got
            if self._token():
                ok_c, data_c, _st = await self._curl_json(
                    "panel/api/server/status", max_time=4
                )
                if ok_c:
                    return AdapterResult(success=True, raw=data_c)
                ok_c2, data_c2, _st2 = await self._curl_json(
                    "panel/api/inbounds/list/slim", max_time=4
                )
                if ok_c2:
                    return AdapterResult(success=True, raw=data_c2)
            if last_fail is not None:
                return last_fail
            return AdapterResult(
                success=False, error="timeout یا عدم دسترسی به API سنایی"
            )
        except Exception as e:
            return AdapterResult(success=False, error=str(e))

    async def _post_clients_add(
        self,
        client_obj: dict[str, Any],
        inbound_ids: list[int],
    ) -> tuple[bool, httpx.Response | None, Any, str]:
        """POST panel/api/clients/add via httpx (2 tries) with curl fallback."""
        add_body = {"client": client_obj, "inboundIds": inbound_ids}
        add_to = httpx.Timeout(35.0, connect=8.0)
        resp: httpx.Response | None = None
        ok = False
        data: Any = {}
        last_transport = ""
        transport_failed = False
        for attempt in range(2):
            try:
                resp = await self._request(
                    "POST",
                    "panel/api/clients/add",
                    json=add_body,
                    timeout=add_to,
                )
                ok, data = ok_json(resp)
                transport_failed = False
                break
            except Exception as exc:  # noqa: BLE001
                last_transport = _exc_text(exc)
                transport_failed = True
                await self._reset_client()
                if attempt == 0:
                    await asyncio.sleep(0.4)
        if transport_failed or resp is None:
            # httpx often fails TLS to flaky 3x-ui while curl -4 works.
            cok, cdata, cst = await self._curl_json(
                "panel/api/clients/add",
                max_time=40,
                method="POST",
                json_body=add_body,
            )
            if cok:
                return True, None, cdata, ""
            cmsg = ""
            if isinstance(cdata, dict):
                cmsg = str(cdata.get("msg") or cdata.get("error") or "").strip()
                if cmsg and cst >= 400 and str(cst) not in cmsg:
                    cmsg = f"{cmsg} (HTTP {cst})"
            return (
                False,
                None,
                cdata,
                cmsg or last_transport or "sanaei unreachable: اتصال به پنل برقرار نشد",
            )
        return ok, resp, data, ""

    async def create_user(self, payload: UserPayload) -> AdapterResult:
        try:
            client_obj = self._client_payload(payload)
            # Prefer panel.meta / payload inbound_ids — listing all inbounds on a
            # hot 3x-ui can take longer than the create POST itself.
            requested = _normalize_inbound_ids(
                payload.config.get("inbound_ids")
                or (self.meta or {}).get("inbound_ids")
            )
            if requested:
                inbound_ids = list(requested)
                cached_live = self._cached_live_inbound_ids()
                if cached_live:
                    valid_cached = [iid for iid in inbound_ids if iid in cached_live]
                    if valid_cached:
                        if len(valid_cached) < len(inbound_ids):
                            dropped = [iid for iid in inbound_ids if iid not in valid_cached]
                            logger.warning(
                                "sanaei create_user skipped cached missing inbound_ids=%s using=%s",
                                dropped,
                                valid_cached,
                            )
                        inbound_ids = valid_cached
                    elif self._cached_live_inbound_ids(max_age=_LIVE_INBOUND_IDS_EMPTY_TTL) is not None:
                        return AdapterResult(
                            success=False,
                            error=(
                                f"اینباند انتخاب‌شده ({inbound_ids}) روی پنل سنایی وجود ندارد "
                                f"(اینباندهای موجود: {cached_live}) — تنظیمات اینباند پنل یا گروه را به‌روزرسانی کنید"
                            ),
                        )
            else:
                inbound_ids = await self._list_inbound_ids()
            if not inbound_ids:
                return AdapterResult(success=False, error="هیچ inbound فعالی در سنایی پیدا نشد")

            ok, resp, data, transport_err = await self._post_clients_add(
                client_obj, inbound_ids
            )
            if ok:
                links = await self._fetch_links(client_obj["email"], client_obj["subId"])
                return AdapterResult(
                    success=True,
                    remote_username=client_obj["email"],
                    remote_id=client_obj["email"],
                    uuid=client_obj["id"],
                    links=links,
                    raw=data,
                )

            explain = self._explain_fail(resp, data) if resp is not None else transport_err
            if _is_missing_inbound_err(explain):
                missing_id = _parse_missing_inbound_id(explain)
                live_ids = await self._refresh_live_inbound_ids()
                if live_ids:
                    valid_ids = [
                        iid
                        for iid in inbound_ids
                        if iid in live_ids and iid != missing_id
                    ]
                elif missing_id is not None:
                    valid_ids = [iid for iid in inbound_ids if iid != missing_id]
                else:
                    valid_ids = []

                if valid_ids and valid_ids != inbound_ids:
                    dropped = [iid for iid in inbound_ids if iid not in valid_ids]
                    logger.warning(
                        "sanaei create_user dropped missing inbound_ids=%s retrying with %s",
                        dropped,
                        valid_ids,
                    )
                    inbound_ids = valid_ids
                    ok, resp, data, transport_err = await self._post_clients_add(
                        client_obj, inbound_ids
                    )
                    if ok:
                        links = await self._fetch_links(
                            client_obj["email"], client_obj["subId"]
                        )
                        return AdapterResult(
                            success=True,
                            remote_username=client_obj["email"],
                            remote_id=client_obj["email"],
                            uuid=client_obj["id"],
                            links=links,
                            raw=data,
                        )
                    explain = (
                        self._explain_fail(resp, data)
                        if resp is not None
                        else transport_err
                    )

                if not valid_ids or _is_missing_inbound_err(explain):
                    if live_ids:
                        return AdapterResult(
                            success=False,
                            error=(
                                f"اینباند انتخاب‌شده ({inbound_ids}) روی پنل سنایی وجود ندارد "
                                f"(اینباندهای موجود: {live_ids}) — تنظیمات اینباند پنل یا گروه را به‌روزرسانی کنید"
                            ),
                        )
                    return AdapterResult(success=False, error=explain)

            if resp is None:
                return AdapterResult(success=False, error=transport_err)

            # Already present (same email/uuid) — treat as success ONLY when the
            # conflict name is ours. Never adopt foreign shorts like ``sus`` or
            # merge a group-scoped account (``user_g55``) onto another email.
            low = (explain or "").lower()
            if "already in use" in low or "already exist" in low or "duplicate" in low:
                email = client_obj["email"]
                # UUID/subId collision on a distinct client → mint fresh creds once.
                if (
                    ("uuid" in low or "subid" in low or "sub_id" in low)
                    and "email" not in low
                ):
                    retry_obj = dict(client_obj)
                    retry_obj["id"] = str(uuid_lib.uuid4())
                    retry_obj["subId"] = secrets.token_hex(8)
                    ok_r, resp_r, data_r, _err_r = await self._post_clients_add(
                        retry_obj, inbound_ids
                    )
                    if ok_r:
                        links = await self._fetch_links(
                            retry_obj["email"], retry_obj["subId"]
                        )
                        return AdapterResult(
                            success=True,
                            remote_username=retry_obj["email"],
                            remote_id=retry_obj["email"],
                            uuid=retry_obj["id"],
                            links=links,
                            raw=data_r,
                        )
                    if resp_r is not None:
                        resp, data = resp_r, data_r
                        explain = self._explain_fail(resp_r, data_r)
                        low = (explain or "").lower()

                m = re.search(
                    r"already\s+in\s+use\s*:\s*([A-Za-z0-9_.\-]+)",
                    explain or "",
                    flags=re.I,
                )
                if m:
                    claimed = m.group(1).strip() or email
                    # Group-scoped remote names (e.g. alice_g55) must stay
                    # isolated from sibling groups (alice / alice_g17).
                    if _GROUP_SCOPED_EMAIL_RE.search(str(email)) and claimed.lower() != str(email).lower():
                        return AdapterResult(
                            success=False,
                            error=explain
                            or f"email already in use: {claimed} (group-scoped — refuse adopt)",
                        )
                    try:
                        from app.services.orchestrator import remote_belongs_to_astra_user

                        if claimed.lower() != str(email).lower() and not remote_belongs_to_astra_user(
                            str(email), claimed
                        ):
                            return AdapterResult(
                                success=False,
                                error=explain
                                or f"email already in use: {claimed} (foreign — refuse adopt)",
                            )
                        email = claimed
                    except Exception:  # noqa: BLE001
                        # If ownership helper unavailable, never adopt a different name.
                        if claimed.lower() != str(email).lower():
                            return AdapterResult(
                                success=False,
                                error=explain
                                or f"email already in use: {claimed} (foreign — refuse adopt)",
                            )
                try:
                    got = await self.get_usage(email, email, expand_links=True)
                    if got.success:
                        return got
                except Exception:  # noqa: BLE001
                    pass
                links = await self._fetch_links(email, client_obj.get("subId") or "")
                return AdapterResult(
                    success=True,
                    remote_username=email,
                    remote_id=email,
                    uuid=client_obj["id"],
                    links=links,
                    raw=data,
                )

            settings_payload = json.dumps({"clients": [client_obj]})
            last_err = explain
            for iid in inbound_ids:
                legacy = await self._request(
                    "POST",
                    "panel/api/inbounds/addClient",
                    json={"id": iid, "settings": settings_payload},
                )
                lok, ldata = ok_json(legacy)
                if lok:
                    links = await self._fetch_links(client_obj["email"], client_obj["subId"])
                    return AdapterResult(
                        success=True,
                        remote_username=client_obj["email"],
                        remote_id=client_obj["email"],
                        uuid=client_obj["id"],
                        links=links,
                        raw=ldata,
                    )
                last_err = err_msg(ldata, last_err)

            multi = await self._request(
                "POST",
                "panel/api/inbounds/addClientInbounds",
                json={"settings": settings_payload, "inboundIds": inbound_ids},
            )
            mok, mdata = ok_json(multi)
            if mok:
                links = await self._fetch_links(client_obj["email"], client_obj["subId"])
                return AdapterResult(
                    success=True,
                    remote_username=client_obj["email"],
                    remote_id=client_obj["email"],
                    uuid=client_obj["id"],
                    links=links,
                    raw=mdata,
                )
            return AdapterResult(success=False, error=err_msg(mdata, last_err))
        except Exception as e:
            return AdapterResult(success=False, error=_exc_text(e))

    async def modify_user(self, payload: UserPayload) -> AdapterResult:
        try:
            client_obj = self._client_payload(payload)
            explain = "update failed"
            resp = None
            data: Any = {}
            for cand in _email_candidates(payload.username):
                cand_obj = dict(client_obj)
                cand_obj["email"] = cand
                resp = await self._request(
                    "POST",
                    f"panel/api/clients/update/{cand}",
                    json=cand_obj,
                )
                ok, data = ok_json(resp)
                if ok:
                    links = await self._fetch_links(cand, cand_obj["subId"])
                    return AdapterResult(
                        success=True,
                        remote_username=cand,
                        remote_id=cand,
                        uuid=cand_obj["id"],
                        links=links,
                        raw=data,
                    )
                explain = self._explain_fail(resp, data)
                if not _is_record_not_found_err(explain):
                    break

            # Modern 3x-ui definitively said client does not exist — return 404
            # immediately instead of spamming legacy updateClient endpoints.
            if _is_record_not_found_err(explain):
                return AdapterResult(success=False, error=explain)

            uuid = payload.uuid or client_obj["id"]
            inbound_ids = _normalize_inbound_ids(payload.config.get("inbound_ids"))
            if inbound_ids:
                cached_live = self._cached_live_inbound_ids()
                if cached_live:
                    valid_cached = [iid for iid in inbound_ids if iid in cached_live]
                    if valid_cached:
                        inbound_ids = valid_cached
            else:
                inbound_ids = await self._list_inbound_ids()
            settings_payload = json.dumps({"clients": [client_obj]})
            for iid in inbound_ids:
                r = await self._request(
                    "POST",
                    f"panel/api/inbounds/updateClient/{uuid}",
                    json={"id": iid, "settings": settings_payload},
                )
                rok, rdata = ok_json(r)
                if rok:
                    return AdapterResult(
                        success=True, remote_username=payload.username, uuid=uuid, raw=rdata
                    )
            return AdapterResult(success=False, error=explain)
        except Exception as e:
            return AdapterResult(success=False, error=str(e))

    async def delete_user(self, username: str, remote_id: str | None = None) -> AdapterResult:
        try:
            email = (remote_id or username or "").strip()
            last_err = "delete failed"
            candidates = _email_candidates(email)
            all_not_found = bool(candidates)
            for cand in candidates:
                resp = await self._request("POST", f"panel/api/clients/del/{cand}")
                ok, data = ok_json(resp)
                if ok:
                    return AdapterResult(success=True, raw=data)
                last_err = err_msg(data, f"HTTP {resp.status_code}")
                low = last_err.lower()
                if not any(x in low for x in ("not found", "404", "does not exist")):
                    all_not_found = False
            if all_not_found:
                return AdapterResult(success=True)

            inbound_ids = await self._list_inbound_ids()
            uuid = None
            for cand in candidates:
                try:
                    t = await self._request("GET", f"panel/api/clients/traffic/{cand}")
                    tok, tdata = ok_json(t)
                    if tok and isinstance(tdata, dict):
                        obj = tdata.get("obj")
                        if isinstance(obj, dict):
                            uuid = obj.get("uuid") or obj.get("id")
                            if uuid:
                                break
                except Exception:  # noqa: BLE001
                    pass

            if uuid and inbound_ids:
                any_ok = False
                for iid in inbound_ids:
                    r = await self._request(
                        "POST",
                        f"panel/api/inbounds/{iid}/delClient/{uuid}",
                    )
                    rok, rdata = ok_json(r)
                    if rok:
                        any_ok = True
                    else:
                        last_err = err_msg(rdata, last_err)
                if any_ok:
                    return AdapterResult(success=True)

            return AdapterResult(success=False, error=last_err)
        except Exception as e:
            return AdapterResult(success=False, error=str(e))

    @staticmethod
    def _sum_up_down(obj: Any) -> int | None:
        """Extract used bytes from traffic payload (dict or list of clients).

        When a list contains duplicate references to the same ``ClientTraffic``
        row (identical positive ``id``), count each unique ``id`` once while
        summing all distinct rows.
        """
        if isinstance(obj, list):
            total = 0
            found = False
            seen_ids: set[int] = set()
            for item in obj:
                if not isinstance(item, dict):
                    continue
                if "up" not in item and "down" not in item:
                    continue
                sid = _positive_int(item.get("id"))
                if sid > 0:
                    if sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                found = True
                total += max(0, int(item.get("up") or 0) + int(item.get("down") or 0))
            return total if found else None
        if isinstance(obj, dict):
            if "up" in obj or "down" in obj:
                return max(0, int(obj.get("up") or 0) + int(obj.get("down") or 0))
            # nested client / obj
            nested = obj.get("client") or obj.get("obj")
            if nested is not None and nested is not obj:
                return SanaeiAdapter._sum_up_down(nested)
        return None

    @staticmethod
    def _sanaei_expiry_ms(obj: Any) -> int | None:
        """3x-ui expiryTime in ms. Negative = still on_hold duration."""
        if isinstance(obj, list):
            best: int | None = None
            for item in obj:
                got = SanaeiAdapter._sanaei_expiry_ms(item)
                if got is None:
                    continue
                if best is None:
                    best = got
                elif got > 0 and (best <= 0 or got > best):
                    best = got
            return best
        if isinstance(obj, dict):
            if "expiryTime" in obj:
                try:
                    return int(obj.get("expiryTime") or 0)
                except (TypeError, ValueError):
                    return None
            nested = obj.get("obj") or obj.get("client")
            if nested is not None and nested is not obj:
                return SanaeiAdapter._sanaei_expiry_ms(nested)
        return None

    @staticmethod
    def _sanaei_hold_fields(raw: Any) -> tuple[str | None, int | None]:
        """Map 3x-ui expiryTime to (remote_status, remote_expire unix)."""
        ems = SanaeiAdapter._sanaei_expiry_ms(raw)
        if ems is None:
            return None, None
        if ems < 0:
            return "on_hold", None
        if ems == 0:
            return None, None
        return "active", coerce_unix_ts(ems) or None

    async def reset_usage(self, username: str, remote_id: str | None = None) -> AdapterResult:
        """Best-effort reset client traffic on 3x-ui / Sanaei."""
        try:
            email = (remote_id or username or "").strip()
            if not email:
                return AdapterResult(success=False, error="email/username خالی است")
            last_err = "reset failed"
            candidates = _email_candidates(email)
            # Global-by-email endpoints (common on recent 3x-ui)
            for cand in candidates:
                for path in (
                    f"panel/api/inbounds/resetClientTraffic/{cand}",
                    f"panel/api/inbounds/resetClientTraffics/{cand}",
                    f"panel/api/clients/reset/{cand}",
                ):
                    resp = await self._request("POST", path)
                    ok, data = ok_json(resp)
                    if ok:
                        return AdapterResult(
                            success=True, remote_username=cand, used_traffic=0, raw=data
                        )
                    last_err = err_msg(data, f"HTTP {resp.status_code}")
            # Per-inbound fallback
            inbound_ids = await self._list_inbound_ids()
            any_ok = False
            matched_cand = email
            for cand in candidates:
                for iid in inbound_ids:
                    resp = await self._request(
                        "POST", f"panel/api/inbounds/{iid}/resetClientTraffic/{cand}"
                    )
                    ok, data = ok_json(resp)
                    if ok:
                        any_ok = True
                        matched_cand = cand
                    else:
                        last_err = err_msg(data, last_err)
                if any_ok:
                    break
            if any_ok:
                return AdapterResult(success=True, remote_username=matched_cand, used_traffic=0)
            return AdapterResult(success=False, error=last_err)
        except Exception as e:
            return AdapterResult(success=False, error=str(e))

    def _inbounds_cache_key(self) -> str:
        return f"{(self.base_url or '').rstrip('/')}|{self._token()[:12]}"

    async def _raw_inbounds_for_usage(self) -> list[dict[str, Any]]:
        """Full inbound objects (with clientStats) — not the slim UI catalog."""
        key = self._inbounds_cache_key()
        hit = _INBOUNDS_CACHE.get(key)
        if hit and (time.monotonic() - float(hit[0])) < float(_INBOUNDS_TTL):
            return list(hit[1])
        try:
            resp = await self._request("GET", "panel/api/inbounds/list")
            ok, data = ok_json(resp)
            if not ok:
                return []
            obj = data.get("obj") if isinstance(data, dict) else data
            out = (
                [x for x in obj if isinstance(x, dict)] if isinstance(obj, list) else []
            )
            if out:
                self._record_live_inbound_ids(out)
                _INBOUNDS_CACHE[key] = (time.monotonic(), out)
                if len(_INBOUNDS_CACHE) > 32:
                    # Drop oldest entries — tiny panel fleet.
                    for old_k, _ in sorted(
                        ((k, v[0]) for k, v in _INBOUNDS_CACHE.items()),
                        key=lambda kv: kv[1],
                    )[:8]:
                        _INBOUNDS_CACHE.pop(old_k, None)
            return out
        except Exception as exc:  # noqa: BLE001
            logger.warning("sanaei raw inbounds failed: %s", exc)
            return []

    async def _usage_from_inbounds_scan(
        self, email: str
    ) -> tuple[int | None, Any]:
        """Sum distinct traffic records for this email across inbounds (deduped by stat id)."""
        try:
            inbounds = await self._raw_inbounds_for_usage()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sanaei inbound scan failed: %s", exc)
            return None, None
        return sanaei_email_usage_from_inbounds(inbounds, email)

    async def get_usage(
        self,
        username: str,
        remote_id: str | None = None,
        expand_links: bool = True,  # noqa: ARG002 — accepted for Worker API parity
    ) -> AdapterResult:
        try:
            email = (remote_id or username or "").strip()
            if not email:
                return AdapterResult(success=False, error="email/username خالی است")

            candidates = _email_candidates(email)
            matched_email = email
            last_resp = None
            last_data: Any = None
            best: int | None = None
            best_raw: Any = None
            authoritative_missing = False
            saw_404 = 0
            tried = 0

            for cand in candidates:
                cand_null = False
                cand_404 = 0
                cand_tried = 0
                for path in (
                    f"panel/api/clients/traffic/{cand}",
                    f"panel/api/inbounds/getClientTraffics/{cand}",
                    f"panel/api/inbounds/getClientTrafficsByEmail/{cand}",
                ):
                    try:
                        resp = await self._request("GET", path)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("sanaei get_usage %s: %s", path, exc)
                        continue
                    tried += 1
                    cand_tried += 1
                    last_resp = resp
                    code = int(getattr(resp, "status_code", 0) or 0)
                    if code == 404:
                        if _is_json_business_error(resp):
                            cand_null = True
                            break
                        saw_404 += 1
                        cand_404 += 1
                        continue
                    ok, data = ok_json(resp)
                    last_data = data
                    if not ok:
                        continue
                    # 3x-ui returns HTTP 200 {"success": true, "obj": null} when
                    # this exact-case email has no client record.
                    if (
                        isinstance(data, dict)
                        and data.get("success") is True
                        and "obj" in data
                        and data.get("obj") is None
                    ):
                        cand_null = True
                        break
                    obj: Any = data
                    if isinstance(data, dict):
                        obj = data.get("obj") if data.get("obj") is not None else data
                    used = self._sum_up_down(obj)
                    ems = self._sanaei_expiry_ms(obj)
                    if used is None and ems is None:
                        continue
                    if used is None:
                        used = 0
                    # Keep the largest — some endpoints return one inbound only
                    if best is None or used > best:
                        best = used
                        best_raw = data
                        matched_email = cand
                    if path.startswith("panel/api/clients/traffic/"):
                        break
                if best is not None:
                    break
                if cand_null:
                    authoritative_missing = True
                    continue
                if cand_404 > 0 and cand_404 >= max(1, cand_tried):
                    authoritative_missing = True
                    continue
                # Non-404 transport/API error on primary candidate — stop retrying
                authoritative_missing = False
                break

            # Missing client across every tried casing: do NOT scan all inbounds
            # (that was the Worker HTTP 404 / timeout storm amplifier).
            if best is None and (
                authoritative_missing
                or (saw_404 > 0 and saw_404 >= max(1, tried))
            ):
                return AdapterResult(
                    success=False,
                    error="HTTP 404 Not Found",
                    remote_username=email,
                )

            scanned = None
            scanned_raw = None
            if best is None:
                scanned, scanned_raw = await self._usage_from_inbounds_scan(email)
            if scanned is not None and (best is None or scanned > best):
                best = scanned
                best_raw = scanned_raw if scanned_raw is not None else {
                    "scanned": True,
                    "used": scanned,
                }
                if isinstance(scanned_raw, dict) and scanned_raw.get("email"):
                    matched_email = str(scanned_raw["email"]).strip() or matched_email
                elif isinstance(scanned_raw, list) and scanned_raw and isinstance(scanned_raw[0], dict):
                    matched_email = str(scanned_raw[0].get("email") or "").strip() or matched_email

            if best is not None:
                st, exp = self._sanaei_hold_fields(best_raw)
                if scanned_raw is not None:
                    st2, exp2 = self._sanaei_hold_fields(scanned_raw)
                    # Prefer a converted (positive) clock from any inbound
                    if exp2 and (not exp or (st2 == "active" and st != "active")):
                        st, exp = st2, exp2
                links: list[str] = []
                if expand_links:
                    sub_id = None
                    try:
                        obj = best_raw
                        if isinstance(best_raw, dict):
                            obj = (
                                best_raw.get("obj")
                                if best_raw.get("obj") is not None
                                else best_raw
                            )
                        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                            obj = obj[0]
                        if isinstance(obj, dict):
                            sub_id = obj.get("subId") or obj.get("sub_id")
                    except Exception:  # noqa: BLE001
                        sub_id = None
                    try:
                        links = await self._fetch_links(matched_email, sub_id)
                    except Exception:  # noqa: BLE001
                        links = []
                return AdapterResult(
                    success=True,
                    remote_username=matched_email,
                    used_traffic=int(best),
                    links=links,
                    raw=best_raw,
                    remote_status=st,
                    remote_expire=exp,
                )

            if last_resp is not None:
                return AdapterResult(
                    success=False, error=self._explain_fail(last_resp, last_data)
                )
            return AdapterResult(success=False, error="دریافت ترافیک سنایی ناموفق")
        except Exception as e:
            return AdapterResult(success=False, error=str(e))

    async def _fetch_links(self, email: str, sub_id: str | None = None) -> list[str]:
        """Pull share links; retry briefly — create often races the links API."""
        out: list[str] = []
        candidates = _email_candidates(email)
        for attempt in range(3):
            links: list[str] = []
            for cand in candidates:
                try:
                    resp = await self._request("GET", f"panel/api/clients/links/{cand}")
                    ok, data = ok_json(resp)
                    if ok and isinstance(data, dict):
                        obj = data.get("obj") or data
                        got_links = self._extract_links(obj)
                        if got_links:
                            links.extend(got_links)
                            break
                except Exception:
                    pass
            if sub_id:
                try:
                    resp = await self._request(
                        "GET", f"panel/api/clients/subLinks/{sub_id}"
                    )
                    ok, data = ok_json(resp)
                    if ok and isinstance(data, dict):
                        links.extend(self._extract_links(data.get("obj") or data))
                except Exception:
                    pass
            # Discover subId from traffic if caller didn't pass one
            if not links and not sub_id:
                for cand in candidates:
                    try:
                        resp = await self._request(
                            "GET", f"panel/api/clients/traffic/{cand}"
                        )
                        ok, data = ok_json(resp)
                        if ok and isinstance(data, dict):
                            obj = data.get("obj") if data.get("obj") is not None else data
                            if isinstance(obj, dict):
                                sid = obj.get("subId") or obj.get("sub_id")
                                if sid:
                                    sub_id = str(sid)
                                    break
                    except Exception:
                        pass
                if sub_id:
                    continue
            seen: set[str] = set()
            out = []
            for L in links:
                if L and L not in seen:
                    seen.add(L)
                    out.append(L)
            if out:
                return out
            if attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
        return out

    def _extract_links(self, obj: Any) -> list[str]:
        found: list[str] = []
        if isinstance(obj, str) and "://" in obj:
            found.append(obj)
        elif isinstance(obj, list):
            for item in obj:
                found.extend(self._extract_links(item))
        elif isinstance(obj, dict):
            for v in obj.values():
                found.extend(self._extract_links(v))
        return found

    async def get_subscription_links(self, username: str, remote_id: str | None = None) -> AdapterResult:
        try:
            email = remote_id or username
            links = await self._fetch_links(email)
            return AdapterResult(success=True, remote_username=email, links=links)
        except Exception as e:
            return AdapterResult(success=False, error=str(e))
