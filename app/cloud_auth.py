# -*- coding: utf-8 -*-
"""
Cloud Authentication & Admin Proxy Client for Windows Desktop Edition.

Architecture:
- User accounts, invite-code registration, password verification, account active/disabled state,
  roles, tiers, and admin user/invite management remain authoritative on the VPS (`wuliao.xxbot.org`).
- All monitoring data, 7-day history, PK queries, short-video/product reports, live recordings,
  Cookies, recorder preferences, and local tools remain 100% local on the user's machine
  (strictly isolated per cloud `user_id` inside local SQLite).
"""

from __future__ import annotations

import http.cookies
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from loguru import logger

from app.paths import get_writable_data_root

DEFAULT_CLOUD_AUTH_URL = "https://wuliao.xxbot.org"
SESSION_COOKIE_NAME = "pulse_session"


def _build_ssl_context() -> ssl.SSLContext:
    """Build verified TLS context using certifi CA bundle (reliable inside PyInstaller .exe)."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _extract_session_cookie(headers: Any) -> str:
    """Extract `pulse_session` value from one or more HTTP Set-Cookie response headers."""
    raw_list: list[str] = []
    if hasattr(headers, "get_all"):
        raw_list = headers.get_all("Set-Cookie") or []
    elif isinstance(headers, dict):
        v = headers.get("Set-Cookie") or headers.get("set-cookie")
        if v:
            raw_list = [v] if isinstance(v, str) else list(v)
    for raw in raw_list:
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            continue
        morsel = jar.get(SESSION_COOKIE_NAME)
        if morsel and morsel.value:
            return str(morsel.value).strip()
    return ""


class CloudAuthClient:
    """Thread-safe HTTPS client bridging Desktop local server to the VPS user/auth system."""

    CACHE_TTL_SEC = 120.0
    TRANSIENT_GRACE_SEC = 25.0
    MAX_TRANSIENT_FAILS = 3

    def __init__(self, base_url: str = DEFAULT_CLOUD_AUTH_URL, timeout: float = 12.0) -> None:
        self.base_url = str(base_url or DEFAULT_CLOUD_AUTH_URL).strip().rstrip("/")
        self.timeout = float(timeout)
        self._ssl_ctx = _build_ssl_context()
        self._lock = threading.RLock()
        # token -> {"user": dict, "tiers": dict, "verified_at": float, "fail_streak": int}
        self._cache: dict[str, dict[str, Any]] = {}

    @property
    def session_file(self) -> Path:
        return get_writable_data_root() / ".cloud_session"

    def load_saved_token(self) -> str:
        """Load persisted VPS session token for auto-remember across Desktop .exe restarts."""
        p = self.session_file
        if not p.is_file():
            return ""
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("url") == self.base_url:
                return str(data.get("token") or "").strip()
        except Exception:
            pass
        return ""

    def save_token(self, token: str) -> None:
        tok = str(token or "").strip()
        if not tok:
            return
        p = self.session_file
        with self._lock:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"url": self.base_url, "token": tok, "saved_at": time.time()}, ensure_ascii=False),
                    encoding="utf-8",
                )
                tmp.replace(p)
                try:
                    os.chmod(p, 0o600)
                except Exception:
                    pass
            except Exception as exc:
                logger.debug(f"保存云端会话缓存失败: {exc}")

    def clear_saved_token(self, expected_token: str = "") -> None:
        p = self.session_file
        with self._lock:
            if not p.is_file():
                return
            try:
                if expected_token:
                    cur = self.load_saved_token()
                    if cur and cur != expected_token:
                        return
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def evict_token(self, token: str) -> None:
        tok = str(token or "").strip()
        if not tok:
            return
        with self._lock:
            self._cache.pop(tok, None)

    def get_cached_user(self, token: str) -> dict[str, Any] | None:
        """Non-blocking O(1) read of a fresh verified session (returns None if expired/unknown)."""
        tok = str(token or "").strip()
        if not tok:
            return None
        now = time.time()
        with self._lock:
            entry = self._cache.get(tok)
            if not entry:
                return None
            if (now - float(entry.get("verified_at") or 0.0)) <= self.CACHE_TTL_SEC:
                return dict(entry["user"])
        return None

    def _raw_request(
        self,
        method: str,
        path: str,
        token: str = "",
        payload: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        query_string: str = "",
    ) -> tuple[int, dict[str, Any], str]:
        """
        Execute HTTPS request to VPS auth server.
        Tries direct connection first (avoids dead stale Windows proxy settings),
        falling back to OS system proxy if direct connection fails.
        """
        url = f"{self.base_url}{path}"
        if query_string:
            url = f"{url}?{query_string.lstrip('?')}"

        data_bytes: bytes | None = raw_body
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "DouyinLivePulse-Desktop/5.0",
        }
        if payload is not None:
            data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif data_bytes is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        if token:
            headers["Cookie"] = f"{SESSION_COOKIE_NAME}={token}"
            headers["Authorization"] = f"Bearer {token}"

        openers = [
            urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=self._ssl_ctx),
            ),
        ]
        # Only add a second system-proxy opener if the OS actually has a proxy configured
        if urllib.request.getproxies():
            openers.append(
                urllib.request.build_opener(
                    urllib.request.HTTPSHandler(context=self._ssl_ctx),
                )
            )

        is_idempotent = method.upper() in ("GET", "HEAD", "OPTIONS")
        last_exc: Exception | None = None
        for idx, opener in enumerate(openers):
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    status = int(resp.status)
                    body_text = resp.read().decode("utf-8", errors="replace")
                    new_tok = _extract_session_cookie(resp.headers)
                    try:
                        parsed = json.loads(body_text) if body_text.strip() else {}
                    except Exception:
                        parsed = {"ok": False, "error": f"云端返回异常格式 ({status})"}
                    return status, parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}, new_tok
            except urllib.error.HTTPError as he:
                status = int(he.code)
                body_text = ""
                try:
                    body_text = he.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                new_tok = _extract_session_cookie(he.headers)
                try:
                    parsed = json.loads(body_text) if body_text.strip() else {}
                except Exception:
                    parsed = {"ok": False, "error": f"云端认证服务返回错误 ({status})"}
                if not isinstance(parsed, dict):
                    parsed = {"ok": False, "error": f"云端认证服务返回错误 ({status})"}
                return status, parsed, new_tok
            except Exception as exc:
                last_exc = exc
                # Avoid duplicating non-idempotent POST/DELETE mutations after read timeout
                if not is_idempotent and idx == 0 and isinstance(exc, TimeoutError):
                    break
                continue

        raise ConnectionError(f"无法连接云端用户验证服务器 ({self.base_url})，请检查网络连接后重试：{last_exc}")

    def verify_session(
        self,
        token: str,
        force: bool = False,
        allow_grace_on_network_error: bool = False,
    ) -> dict[str, Any]:
        """Verify VPS session token against `{base_url}/api/auth/me` with 120s cache.
        Strictly distinguishes explicit revocation (401/403 or authenticated=False) from
        transient VPS 5xx/429/network errors so rolling restarts never kick active recordings!
        """
        tok = str(token or "").strip()
        if not tok:
            return {"ok": True, "authenticated": False, "user": None, "revoked": False, "network_error": ""}

        now = time.time()
        with self._lock:
            cached = self._cache.get(tok)
            if not force and cached and (now - float(cached.get("verified_at") or 0.0)) <= self.CACHE_TTL_SEC:
                return {
                    "ok": True,
                    "authenticated": True,
                    "user": dict(cached["user"]),
                    "tiers": cached.get("tiers"),
                    "revoked": False,
                    "network_error": "",
                }

        def _handle_transient(err_msg: str) -> dict[str, Any]:
            if (not force or allow_grace_on_network_error) and cached:
                with self._lock:
                    cur = self._cache.get(tok)
                    if cur:
                        cur["fail_streak"] = int(cur.get("fail_streak") or 0) + 1
                        cur["verified_at"] = now - (self.CACHE_TTL_SEC - self.TRANSIENT_GRACE_SEC)
                        return {
                            "ok": True,
                            "authenticated": True,
                            "user": dict(cur["user"]),
                            "tiers": cur.get("tiers"),
                            "revoked": False,
                            "network_error": err_msg,
                        }
            return {
                "ok": False,
                "authenticated": False,
                "user": None,
                "revoked": False,
                "network_error": err_msg,
            }

        try:
            status, data, _ = self._raw_request("GET", "/api/auth/me", token=tok)
        except ConnectionError as exc:
            return _handle_transient(str(exc))

        if status == 200 and data.get("authenticated") is True and isinstance(data.get("user"), dict):
            user = dict(data["user"])
            tiers = data.get("tiers")
            with self._lock:
                self._cache[tok] = {
                    "user": user,
                    "tiers": tiers,
                    "verified_at": time.time(),
                    "fail_streak": 0,
                }
            return {
                "ok": True,
                "authenticated": True,
                "user": user,
                "tiers": tiers,
                "revoked": False,
                "network_error": "",
            }

        # Transient VPS gateway restart (502/503/504), server error (5xx), or rate-limit (429):
        # NEVER treat as account revocation or erase `.cloud_session`!
        if status >= 500 or status == 429 or (status == 200 and "authenticated" not in data):
            return _handle_transient(f"云端验证服务暂时繁忙 ({status})，稍后自动重试")

        # Explicitly unauthenticated, expired, or account disabled/deleted by admin
        if status in (401, 403) or (status == 200 and data.get("authenticated") is False):
            with self._lock:
                self._cache.pop(tok, None)
            self.clear_saved_token(expected_token=tok)
            return {
                "ok": True,
                "authenticated": False,
                "user": None,
                "revoked": True,
                "network_error": "",
            }

        return _handle_transient(f"云端验证服务返回意外状态 ({status})")

    def login(self, username: str, password: str) -> tuple[int, dict[str, Any], str]:
        try:
            status, data, tok = self._raw_request(
                "POST",
                "/api/auth/login",
                payload={"username": username, "password": password},
            )
        except ConnectionError as exc:
            return 503, {"ok": False, "error": str(exc)}, ""
        if status == 200 and data.get("ok") and isinstance(data.get("user"), dict) and tok:
            with self._lock:
                self._cache[tok] = {
                    "user": dict(data["user"]),
                    "tiers": data.get("tiers"),
                    "verified_at": time.time(),
                    "fail_streak": 0,
                }
            self.save_token(tok)
        elif status == 200 and data.get("ok") and not tok:
            return 502, {"ok": False, "error": "云端登录响应缺少会话凭据，请稍后重试"}, ""
        return status, data, tok

    def register(self, username: str, password: str, invite_code: str) -> tuple[int, dict[str, Any], str]:
        try:
            status, data, tok = self._raw_request(
                "POST",
                "/api/auth/register",
                payload={
                    "username": username,
                    "password": password,
                    "invite_code": invite_code,
                },
            )
        except ConnectionError as exc:
            return 503, {"ok": False, "error": str(exc)}, ""
        if status == 200 and data.get("ok") and isinstance(data.get("user"), dict) and tok:
            with self._lock:
                self._cache[tok] = {
                    "user": dict(data["user"]),
                    "tiers": data.get("tiers"),
                    "verified_at": time.time(),
                    "fail_streak": 0,
                }
            self.save_token(tok)
        elif status == 200 and data.get("ok") and not tok:
            return 502, {"ok": False, "error": "云端注册响应缺少会话凭据，请稍后重试"}, ""
        return status, data, tok

    def logout(self, token: str) -> None:
        tok = str(token or "").strip()
        self.evict_token(tok)
        self.clear_saved_token(expected_token=tok)
        if not tok:
            return
        try:
            self._raw_request("POST", "/api/auth/logout", token=tok)
        except Exception:
            pass

    def change_password(self, token: str, old_password: str, new_password: str) -> tuple[int, dict[str, Any]]:
        try:
            status, data, _ = self._raw_request(
                "POST",
                "/api/auth/password",
                token=token,
                payload={"old_password": old_password, "new_password": new_password},
            )
            return status, data
        except ConnectionError as exc:
            return 503, {"ok": False, "error": str(exc)}

    def proxy_request(
        self,
        method: str,
        path: str,
        token: str,
        raw_body: bytes | None = None,
        query_string: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Forward admin API calls directly to VPS user/invite management backend."""
        try:
            status, data, _ = self._raw_request(
                method=method,
                path=path,
                token=token,
                raw_body=raw_body,
                query_string=query_string,
            )
            if status == 401:
                self.evict_token(token)
                self.clear_saved_token(expected_token=token)
            return status, data
        except ConnectionError as exc:
            return 503, {"ok": False, "error": str(exc)}
