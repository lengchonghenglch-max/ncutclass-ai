#!/usr/bin/env python3
"""
Extract NCUT smartclass video replay metadata, playable video URLs, and course transcript.

Supports: https://ncut.smartclass.cn/ (PowerCreator smart classroom platform)

Example:
  python extract_ncut_classroom.py "https://ncut.smartclass.cn/..." --output-dir out
  python extract_ncut_classroom.py "videoID=xxxxxxxx" --output-dir out
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests

try:
    import yaml
except ImportError:
    yaml = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from validate_final_note import validate_markdown_text

# --------------- Constants ---------------

NCUT_BASE = "https://ncut.smartclass.cn"
NCUT_SSO = "https://sso.ncut.edu.cn"

# API endpoint groups
API_VIDEO = f"{NCUT_BASE}/Webapi/V1/Video"
API_VIDEO_LEGACY = f"{NCUT_BASE}/Video"
API_GENERAL = f"{NCUT_BASE}/general/api"
API_PUBLIC = f"{NCUT_BASE}/PublicOperation"
API_SCHOOL = f"{NCUT_BASE}/SchoolSetting"
API_CLASSROOM = f"{NCUT_BASE}/classroom"

SESSION_CACHE_DIR = Path(
    os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
) / "cache" / "ncut"
SESSION_CACHE = SESSION_CACHE_DIR / "session.json"
RUNTIME_BROWSER_PROFILE = SESSION_CACHE_DIR / "browser_runtime_profile"

PPT_OUTLINE_SCRIPT = SCRIPT_DIR / "extract_ppt_outline.py"


# --------------- Helpers ---------------

def configure_utf8_stdio() -> None:
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def utf8_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def current_platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\\\|?*]+', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:120] or "ncut_video"


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.rstrip() + "\n", encoding="utf-8")


def format_seconds(total_seconds: float | int | str) -> str:
    try:
        value = max(0, int(float(total_seconds)))
    except (TypeError, ValueError):
        return ""
    hours, remainder = divmod(value, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def lesson_date_from_timestamp(raw: Any) -> str:
    try:
        ts = int(str(raw or "0"))
    except ValueError:
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts).strftime("%Y-%m-%d")


# --------------- URL / ID Parsing ---------------

def parse_ncut_url(url: str) -> dict[str, str]:
    """Extract videoID / NewId / CourseID from various NCUT URL formats."""
    result: dict[str, str] = {}
    parsed = urlparse(url)

    # Query parameter format (case-insensitive): ?videoID=xxx or ?NewId=xxx
    query_lower = {k.lower(): v for k, v in parse_qs(parsed.query).items()}
    if "videoid" in query_lower:
        result["video_id"] = query_lower["videoid"][0]
    if "newid" in query_lower:
        result["new_id"] = query_lower["newid"][0]
    if "courseid" in query_lower:
        result["course_id"] = query_lower["courseid"][0]

    # Handle direct shorthand: videoID=<number>
    if not result and re.search(r"videoid[=:]([\d]+)", url, re.IGNORECASE):
        m = re.search(r"videoid[=:]([\d]+)", url, re.IGNORECASE)
        if m:
            result["video_id"] = m.group(1)
    if not result and re.search(r"newid[=:]([a-fA-F0-9]+)", url, re.IGNORECASE):
        m = re.search(r"newid[=:]([a-fA-F0-9]+)", url, re.IGNORECASE)
        if m:
            result["new_id"] = m.group(1)

    return result


# --------------- Authentication ---------------

class NcutSession:
    """Manages NCUT authentication and API sessions."""

    def __init__(self, csrk_token: str = ""):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/145.0.0.0 Safari/537.36"
            ),
            "Referer": NCUT_BASE + "/",
        })
        self.csrk_token = csrk_token
        self.auth_source = "none"
        self._runtime_auth_enabled = False
        self._runtime_profile_dir = str(RUNTIME_BROWSER_PROFILE)
        self._runtime_login_timeout = 180
        self._runtime_referer = NCUT_BASE
        # Playwright-based API (browser TLS/cookie stack — replaces requests when available)
        self._playwright: Any = None
        self._api_request: Any = None

    def _refresh_csrk_token_from_cookies(self):
        """Extract csrkToken from session cookies."""
        for cookie in self.session.cookies:
            if cookie.name == "csrkToken":
                self.csrk_token = cookie.value
                return True
            if cookie.name.lower() == "csrktoken":
                self.csrk_token = cookie.value
                return True
        # Also try to get from the redirect token
        for cookie in self.session.cookies:
            if "token" in cookie.name.lower():
                self.csrk_token = cookie.value
                return True
        return False

    def build_api_url(self, path: str, extra_params: dict[str, str] | None = None) -> str:
        """Build a URL. Only appends csrkToken if we have one."""
        if not path.startswith("http"):
            path = NCUT_BASE + path
        params: dict[str, str] = {}
        if self.csrk_token:
            params["csrkToken"] = self.csrk_token
        if extra_params:
            params.update(extra_params)
        if params:
            separator = "&" if "?" in path else "?"
            path = path + separator + urlencode(params)
        return path

    def _is_auth_failure(self, resp: Any) -> bool:
        """Check if an API response indicates authentication failure."""
        url = getattr(resp, "url", "")
        status = getattr(resp, "status", 0) or getattr(resp, "status_code", 0)
        if "Login.aspx" in str(url) or "/Login" in str(url):
            return True
        if status in {401, 403}:
            return True
        return False

    def _do_api_get(self, url: str) -> Any:
        """Execute a GET request, preferring Playwright APIRequestContext."""
        if self._api_request:
            resp = self._api_request.get(url)
            if not resp.ok:
                if self._is_auth_failure(resp):
                    return None
                raise SystemExit(
                    f"API error: HTTP {resp.status} {resp.status_text} for {url}"
                )
            try:
                return resp.json()
            except Exception:
                return resp.text()
        else:
            resp = self.session.get(url, timeout=30, allow_redirects=True)
            if self._is_auth_failure(resp):
                return None
            resp.raise_for_status()
            return resp.json()

    def api_get(self, path: str, extra_params: dict[str, str] | None = None) -> Any:
        """Make an authenticated GET request to the NCUT API."""
        url = self.build_api_url(path, extra_params)
        result = self._do_api_get(url)
        if result is None:
            if self._runtime_auth_enabled:
                self._refresh_via_runtime()
                url = self.build_api_url(path, extra_params)
                result = self._do_api_get(url)
                if result is None:
                    raise SystemExit(
                        "Authentication failed even after browser re-auth. "
                        "Please log in again in the browser window and retry."
                    )
            else:
                raise SystemExit(
                    "NCUT session expired or invalid. Rerun with --browser-runtime-auth to refresh."
                )
        return result

    def _refresh_via_runtime(self):
        """Re-authenticate using Playwright browser runtime.

        After login, creates a Playwright APIRequestContext that shares the
        browser's TLS/cookie stack — this succeeds where Python requests fails
        because the NCUT server detects non-browser TLS fingerprints.
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise SystemExit(
                "Playwright is required for browser runtime auth. "
                "Install: pip install playwright && playwright install chromium"
            ) from exc

        profile_dir = Path(self._runtime_profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)

        captured: dict[str, str] = {"csrk_token": "", "user_name": ""}
        login_complete = threading.Event()

        # Clean up previous Playwright instance if re-authing
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
            self._api_request = None

        # Use start() instead of context manager — Playwright must stay alive
        # for _api_request to work after this function returns.
        playwright = sync_playwright().start()
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=False,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()

                # ── Network interception: capture csrkToken ──
                def _handle_request(request):
                    url = request.url
                    m = re.search(r"[?&]csrkToken=([^&]+)", url)
                    if m:
                        token = m.group(1)
                        if token and token != captured["csrk_token"]:
                            captured["csrk_token"] = token
                            print(f"[DEBUG] Captured csrkToken from: {url.split('?')[0].split('/')[-1]}")

                def _handle_response(response):
                    url = response.url
                    if "GetCurrentUser" in url and response.status == 200:
                        try:
                            body = response.json()
                            if isinstance(body, dict):
                                val = body.get("Value") or body.get("data") or body.get("Data")
                                if val and isinstance(val, dict):
                                    name = val.get("name") or val.get("userName") or val.get("nickname")
                                    if name:
                                        captured["user_name"] = str(name)
                                        login_complete.set()
                                        print(f"[DEBUG] GetCurrentUser OK: user={name}")
                        except Exception:
                            pass

                page.on("request", _handle_request)
                page.on("response", _handle_response)

                page.goto(NCUT_BASE + "/", wait_until="domcontentloaded", timeout=30000)
                print("[DEBUG] Browser opened. Please log in via CAS/SSO if needed.")
                print("[DEBUG] Waiting for GetCurrentUser to succeed (or timeout)...")

                # ── Wait for login ──
                deadline = time.time() + self._runtime_login_timeout
                was_on_external = False
                _fallback_attempted = False
                while time.time() < deadline:
                    current_url = page.url

                    if NCUT_BASE not in current_url and "smartclass.cn" not in current_url:
                        if not was_on_external:
                            print(f"[DEBUG] Navigated to external site (SSO login): {current_url[:80]}")
                        was_on_external = True
                        _fallback_attempted = False

                    if login_complete.is_set():
                        print(f"[DEBUG] Login detected via GetCurrentUser success!")
                        break

                    on_login_page = "/Login.aspx" in current_url
                    if (was_on_external and not _fallback_attempted
                            and NCUT_BASE in current_url
                            and not on_login_page
                            and captured["csrk_token"]):
                        _fallback_attempted = True
                        time.sleep(3)
                        # Verify via browser-native fetch() — shares TLS/cookie stack
                        try:
                            verify_result = page.evaluate("""
                                async (token) => {
                                    const url = 'https://ncut.smartclass.cn/PublicOperation/GetCurrentUser?csrkToken=' + token;
                                    const resp = await fetch(url, {headers: {'Referer': 'https://ncut.smartclass.cn/'}});
                                    if (!resp.ok) return null;
                                    return await resp.json();
                                }
                            """, captured["csrk_token"])
                            if verify_result:
                                val = (verify_result.get("Value") or verify_result.get("data")
                                       or verify_result.get("Data") or {})
                                if isinstance(val, dict) and (val.get("name") or val.get("userName")):
                                    captured["user_name"] = str(val.get("name") or val.get("userName"))
                                    print(f"[DEBUG] Verified login via browser fetch: user={captured['user_name']}")
                                    break
                        except Exception as e:
                            print(f"[DEBUG] Browser fetch verify failed: {e}")

                    time.sleep(2)

                if not login_complete.is_set() and not captured["user_name"]:
                    if captured["csrk_token"]:
                        print("[DEBUG] Timeout — testing captured token via browser fetch...")
                        try:
                            verify_result = page.evaluate("""
                                async (token) => {
                                    const url = 'https://ncut.smartclass.cn/PublicOperation/GetCurrentUser?csrkToken=' + token;
                                    const resp = await fetch(url, {headers: {'Referer': 'https://ncut.smartclass.cn/'}});
                                    if (!resp.ok) return null;
                                    return await resp.json();
                                }
                            """, captured["csrk_token"])
                            if verify_result:
                                val = (verify_result.get("Value") or verify_result.get("data")
                                       or verify_result.get("Data") or {})
                                if isinstance(val, dict) and (val.get("name") or val.get("userName")):
                                    captured["user_name"] = str(val.get("name") or val.get("userName"))
                                    print(f"[DEBUG] Token works via browser! user={captured['user_name']}")
                        except Exception as e:
                            print(f"[DEBUG] Final browser fetch failed: {e}")

                if not captured["csrk_token"]:
                    raise SystemExit(
                        "No csrkToken captured from browser traffic.\n"
                        "Make sure you completed the full login flow in the browser."
                    )
                self.csrk_token = captured["csrk_token"]

                # ── Create Playwright APIRequestContext from browser cookies ──
                # This is the key fix: instead of copying cookies to requests.Session
                # (which the NCUT server rejects due to TLS fingerprinting), we use
                # Playwright's APIRequestContext that shares the browser's network stack.
                storage_state = context.storage_state()
                cookie_names = [c.get('name', '?') + '@' + c.get('domain', '?')
                                for c in storage_state.get('cookies', [])]
                print(f"[DEBUG] Browser cookies: {cookie_names}")
                print(f"[DEBUG] Captured csrkToken: {captured['csrk_token'][:20]}")

                self._storage_state = storage_state
                self._api_request = playwright.request.new_context(
                    storage_state=storage_state,
                )
                print("[DEBUG] Created Playwright APIRequestContext from browser storage state.")
                self._playwright = playwright

                # Also save to requests session (best-effort, for cached session compat)
                for c in storage_state.get("cookies", []):
                    domain = c.get("domain", "")
                    if "sso.ncut.edu.cn" in domain:
                        continue
                    name = c.get("name", "")
                    value = c.get("value", "")
                    self.session.cookies.set(name, value, domain=domain)
                    if "ncut.edu.cn" in domain and "smartclass.cn" not in domain:
                        self.session.cookies.set(name, value, domain="ncut.smartclass.cn")

            finally:
                context.close()
                print("[DEBUG] Browser closed. API calls will use Playwright APIRequestContext.")
        except Exception:
            playwright.stop()
            raise


def build_session(
    *,
    allow_runtime_auth: bool = False,
    runtime_profile_dir: Path | None = None,
    runtime_login_timeout: int = 180,
) -> NcutSession:
    """Build an authenticated NCUT session."""
    ncut = NcutSession("")

    # Try loading cached session with Playwright APIRequestContext
    if SESSION_CACHE.exists():
        print(f"[DEBUG] Found cached session: {SESSION_CACHE}")
        try:
            cache = json.loads(SESSION_CACHE.read_text(encoding="utf-8"))
            token = cache.get("csrk_token", "")
            storage_state = cache.get("storage_state")
            cookies = cache.get("cookies", {})
            if not token:
                print("[DEBUG] Cached session has no csrkToken, skipping.")
            elif not storage_state and not cookies:
                print("[DEBUG] Cached session has no cookies, skipping.")
            else:
                ncut.csrk_token = token
                # Also set requests cookies for backward compat
                for name, value in cookies.items():
                    ncut.session.cookies.set(name, value)
                ncut.auth_source = "cached"
                # Try Playwright APIRequestContext if storage_state available
                if storage_state:
                    try:
                        from playwright.sync_api import sync_playwright
                        pw = sync_playwright().start()
                        ncut._api_request = pw.request.new_context(
                            storage_state=storage_state,
                        )
                        ncut._playwright = pw
                        print("[DEBUG] Recreated Playwright APIRequestContext from cached storage_state.")
                    except Exception as e:
                        print(f"[DEBUG] Failed to create APIRequestContext from cache: {e}")
                # Verify
                try:
                    user_info = ncut.api_get("/PublicOperation/GetCurrentUser")
                    if isinstance(user_info, dict) and user_info.get("Success") is not False:
                        print("[DEBUG] Cached session verified OK.")
                        return ncut
                    else:
                        print("[DEBUG] Cached session expired (auth check failed).")
                        ncut._api_request = None
                        if ncut._playwright:
                            try:
                                ncut._playwright.stop()
                            except Exception:
                                pass
                            ncut._playwright = None
                except Exception as e:
                    print(f"[DEBUG] Cached session verification error: {e}")
                    ncut._api_request = None
                    if ncut._playwright:
                        try:
                            ncut._playwright.stop()
                        except Exception:
                            pass
                        ncut._playwright = None
        except (json.JSONDecodeError, OSError) as e:
            print(f"[DEBUG] Failed to read cached session: {e}")
    else:
        print(f"[DEBUG] No cached session at: {SESSION_CACHE}")

    # Try browser runtime auth
    if allow_runtime_auth:
        ncut._runtime_auth_enabled = True
        if runtime_profile_dir:
            ncut._runtime_profile_dir = str(runtime_profile_dir)
        ncut._runtime_login_timeout = runtime_login_timeout
        ncut._refresh_via_runtime()
        # Verify
        print("[DEBUG] Verifying browser auth session with GetCurrentUser...")
        try:
            user_info = ncut.api_get("/PublicOperation/GetCurrentUser")
            print(f"[DEBUG] Verify response Success={user_info.get('Success') if isinstance(user_info, dict) else 'N/A'}")
            if isinstance(user_info, dict) and user_info.get("Success") is not False:
                ncut.auth_source = "runtime"
                SESSION_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                cache_data: dict[str, Any] = {
                    "csrk_token": ncut.csrk_token or "",
                    "cookies": {c.name: c.value for c in ncut.session.cookies},
                    "saved_at": int(time.time()),
                }
                if hasattr(ncut, '_storage_state') and ncut._storage_state:
                    cache_data["storage_state"] = ncut._storage_state
                SESSION_CACHE.write_text(json.dumps(
                    cache_data, ensure_ascii=False, indent=2
                ), encoding="utf-8")
                print(f"[DEBUG] Session cached to: {SESSION_CACHE}")
                return ncut
            else:
                print("[WARNING] Browser auth completed but session verification failed.")
        except Exception as e:
            print(f"[WARNING] Browser auth session verification error: {e}")

    raise SystemExit(
        "No NCUT session found. Rerun with --browser-runtime-auth "
        "to log in via browser and save the session."
    )


# --------------- NCUT API Wrappers ---------------

def _unwrap_response(data: Any) -> Any:
    """Unwrap NCUT API response: handle Value/Data/data/Success wrappers."""
    if isinstance(data, dict):
        # NCUT uses "Value" as the primary data key
        inner = data.get("Value")
        if inner is not None:
            return inner
        # Also try common alternatives
        for key in ("data", "Data", "rows", "items", "list"):
            inner = data.get(key)
            if inner is not None:
                return inner
    return data


def fetch_video_list(ncut: NcutSession, course_id: str = "", page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    """Fetch video list from GetMyVideoList."""
    params: dict[str, str] = {
        "PageSize": str(page_size),
        "PageNumber": str(page),
        "Order": "1",
    }
    if course_id:
        params["CourseID"] = course_id
    data = ncut.api_get("/Webapi/V1/Video/GetMyVideoList", params)
    items = _unwrap_response(data)
    # Sometimes the list is double-wrapped or nested
    if isinstance(items, dict):
        items = _unwrap_response(items)
    return list(items) if isinstance(items, list) else []


def fetch_video_detail(ncut: NcutSession, new_id: str) -> dict[str, Any]:
    """Fetch video detail from GetVideoInfoDtoByID."""
    data = ncut.api_get("/Video/GetVideoInfoDtoByID", {"NewId": new_id})
    result = _unwrap_response(data)
    return result if isinstance(result, dict) else {}


def fetch_user_view_info(ncut: NcutSession, video_id: str) -> dict[str, Any]:
    """Fetch user view info for a video."""
    data = ncut.api_get("/Webapi/V1/Video/GetUserViewVideoInfo", {"videoID": video_id})
    result = _unwrap_response(data)
    return result if isinstance(result, dict) else {}


def fetch_transcript(ncut: NcutSession, video_guid: str) -> tuple[list[dict[str, Any]], str]:
    """Fetch video transcript/subtitle from GetResultsByVideoGuid."""
    try:
        data = ncut.api_get(
            "/Webapi/V1/VideoAudioTranscodeResult/GetResultsByVideoGuid",
            {"videoGuid": video_guid},
        )
    except requests.HTTPError:
        return [], ""

    # Parse transcript data (format depends on PowerCreator platform response)
    result_data = _unwrap_response(data)
    if isinstance(result_data, dict):
        result_data = _unwrap_response(result_data)  # double-unwrap if nested

    segments: list[dict[str, Any]] = []
    if isinstance(result_data, list):
        for item in result_data:
            if not isinstance(item, dict):
                continue
            # Try different common transcript field names
            begin = item.get("begin_sec", item.get("BeginSec", item.get("beginSec",
                        item.get("start_time", item.get("StartTime", item.get("start", 0))))))
            end = item.get("end_sec", item.get("EndSec", item.get("endSec",
                      item.get("end_time", item.get("EndTime", item.get("end", 0))))))
            text = item.get("text", item.get("Text", item.get("content",
                           item.get("Content", item.get("subtitle", "")))))
            segments.append({
                "begin_sec": float(begin) if begin else 0,
                "end_sec": float(end) if end else 0,
                "text": str(text or ""),
            })
    elif isinstance(result_data, dict):
        # Maybe nested in a sub-list
        for key in ("list", "items", "segments", "subtitles", "transcripts", "results"):
            sub = result_data.get(key, [])
            if isinstance(sub, list):
                for item in sub:
                    if not isinstance(item, dict):
                        continue
                    begin = item.get("begin_sec", item.get("BeginSec", item.get("start_time", 0)))
                    end = item.get("end_sec", item.get("EndSec", item.get("end_time", 0)))
                    text = item.get("text", item.get("Text", item.get("content", "")))
                    segments.append({
                        "begin_sec": float(begin) if begin else 0,
                        "end_sec": float(end) if end else 0,
                        "text": str(text or ""),
                    })
                if sub:
                    break

    # Deduplicate and sort
    seen: set[tuple[float, float, str]] = set()
    merged = []
    for seg in segments:
        key = (seg["begin_sec"], seg["end_sec"], seg["text"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(seg)
    merged.sort(key=lambda x: x["begin_sec"])

    # Also check the legacy VoiceTranscription API as fallback
    if not merged:
        merged = fetch_voice_transcription(ncut, video_guid)

    text = "\n".join(item["text"] for item in merged if item["text"])
    return merged, text


def fetch_voice_transcription(ncut: NcutSession, video_guid: str) -> list[dict[str, Any]]:
    """Fallback: fetch voice transcription from QueryContentAudit."""
    try:
        data = ncut.api_get("/VoiceTranscription/QueryContentAudit", {
            "resourceId": video_guid,
        })
    except requests.HTTPError:
        return []

    result_data = data
    if isinstance(data, dict):
        result_data = data.get("data", data.get("Data", data))

    segments: list[dict[str, Any]] = []
    if isinstance(result_data, list):
        for item in result_data:
            if not isinstance(item, dict):
                continue
            segments.append({
                "begin_sec": float(item.get("beginSec", item.get("begin_sec", 0))),
                "end_sec": float(item.get("endSec", item.get("end_sec", 0))),
                "text": str(item.get("content", item.get("text", ""))),
            })
    elif isinstance(result_data, dict):
        sub = result_data.get("list", result_data.get("items", []))
        if isinstance(sub, list):
            for item in sub:
                if not isinstance(item, dict):
                    continue
                segments.append({
                    "begin_sec": float(item.get("beginSec", item.get("begin_sec", 0))),
                    "end_sec": float(item.get("endSec", item.get("end_sec", 0))),
                    "text": str(item.get("content", item.get("text", ""))),
                })
    return segments


def fetch_chapters(ncut: NcutSession, segment_id: str) -> list[dict[str, Any]]:
    """Fetch video chapter markers."""
    try:
        data = ncut.api_get("/Video/GetSegementChapterTrees", {"segementId": segment_id})
    except requests.HTTPError:
        return []
    result_data = data
    if isinstance(data, dict):
        result_data = data.get("data", data.get("Data", data))
    if isinstance(result_data, list):
        return result_data
    if isinstance(result_data, dict):
        for key in ("list", "items", "children", "nodes"):
            sub = result_data.get(key, [])
            if isinstance(sub, list) and sub:
                return sub
    return []


def get_current_user(ncut: NcutSession) -> dict[str, Any]:
    """Get current user info. Returns empty dict on failure."""
    try:
        data = ncut.api_get("/PublicOperation/GetCurrentUser")
        # Check for auth failure in response body
        if isinstance(data, dict) and data.get("Success") is False:
            msg = data.get("Message", "Authentication failed")
            print(f"[ERROR] GetCurrentUser failed: {msg}")
            return {}
        result = _unwrap_response(data)
        return result if isinstance(result, dict) else {}
    except Exception as e:
        print(f"[ERROR] GetCurrentUser exception: {e}")
        return {}


# --------------- Video Stream URL Discovery ---------------

def fetch_playback_page_html(ncut: NcutSession, video_id: str) -> str:
    """Fetch the video playback page HTML to extract embedded video sources."""
    page_urls = [
        f"{NCUT_BASE}/Video/Play?videoID={video_id}",
        f"{NCUT_BASE}/playback?videoID={video_id}",
        f"{NCUT_BASE}/classroom/playback?videoID={video_id}",
    ]
    for url in page_urls:
        try:
            resp = ncut.session.get(url, timeout=15, allow_redirects=True)
            if resp.status_code == 200 and len(resp.text) > 500:
                return resp.text
        except Exception:
            continue
    return ""


def discover_video_stream_urls(
    ncut: NcutSession,
    video_id: str = "",
    new_id: str = "",
    schedule_id: str = "",
    start_date: str = "",
) -> dict[str, Any]:
    """Discover playable video stream URLs through multiple strategies.

    Strategies (tried in order):
    1. /Webapi/V1/Video/GetPlayUrl
    2. /Webapi/V1/Video/GetVideoPlayInfo
    3. /Video/GetPlayUrl (legacy)
    4. /Webapi/V1/Video/GetVideoStreamInfo
    5. Page scraping: fetch playback page, extract video/m3u8/mp4 URLs
    6. Index.json: fetch CDN index to discover mp4 filenames

    Returns dict with 'streams' list, 'source', and 'urls' keyed by stream kind.
    """
    streams: list[dict[str, str]] = []
    source = ""

    # Strategy 1: /Webapi/V1/Video/GetPlayUrl
    if video_id:
        try:
            data = ncut.api_get("/Webapi/V1/Video/GetPlayUrl", {"videoID": video_id})
            result = _unwrap_response(data)
            if isinstance(result, dict):
                url = result.get("playUrl", result.get("PlayUrl", result.get("url", "")))
                if url and str(url).startswith("http"):
                    streams.append({"url": str(url), "kind": "teacher", "source": "GetPlayUrl"})
                    source = "GetPlayUrl"
            elif isinstance(result, str) and str(result).startswith("http"):
                streams.append({"url": str(result), "kind": "teacher", "source": "GetPlayUrl"})
                source = "GetPlayUrl"
        except Exception:
            pass

    # Strategy 2: /Webapi/V1/Video/GetVideoPlayInfo
    guid = new_id or video_id
    if guid and not streams:
        try:
            data = ncut.api_get("/Webapi/V1/Video/GetVideoPlayInfo", {"videoGuid": guid})
            result = _unwrap_response(data)
            if isinstance(result, dict):
                for key in ("playUrl", "PlayUrl", "videoUrl", "VideoUrl", "url", "streamUrl"):
                    url = result.get(key, "")
                    if url and str(url).startswith("http"):
                        streams.append({"url": str(url), "kind": "teacher", "source": "GetVideoPlayInfo"})
                        source = "GetVideoPlayInfo"
                        break
                if not streams:
                    for stream_key in ("streams", "Streams", "videoList", "playList"):
                        sub_streams = result.get(stream_key, [])
                        if isinstance(sub_streams, list):
                            for s in sub_streams:
                                if isinstance(s, dict):
                                    s_url = s.get("url", s.get("path", s.get("playUrl", "")))
                                    if s_url and str(s_url).startswith("http"):
                                        streams.append({"url": str(s_url), "kind": "stream", "source": "GetVideoPlayInfo"})
                            if streams:
                                source = "GetVideoPlayInfo"
                                break
        except Exception:
            pass

    # Strategy 3: /Video/GetPlayUrl (legacy endpoint)
    if new_id and not streams:
        try:
            data = ncut.api_get("/Video/GetPlayUrl", {"NewId": new_id})
            result = _unwrap_response(data)
            if isinstance(result, dict):
                url = result.get("playUrl", result.get("PlayUrl", result.get("url", "")))
                if url and str(url).startswith("http"):
                    streams.append({"url": str(url), "kind": "teacher", "source": "GetPlayUrl_legacy"})
                    source = "GetPlayUrl_legacy"
            elif isinstance(result, str) and str(result).startswith("http"):
                streams.append({"url": str(result), "kind": "teacher", "source": "GetPlayUrl_legacy"})
                source = "GetPlayUrl_legacy"
        except Exception:
            pass

    # Strategy 4: /Webapi/V1/Video/GetVideoStreamInfo
    if video_id and not streams:
        try:
            data = ncut.api_get("/Webapi/V1/Video/GetVideoStreamInfo", {"videoID": video_id})
            result = _unwrap_response(data)
            if isinstance(result, dict):
                for key in ("playUrl", "streamUrl", "videoUrl", "url", "m3u8", "hls"):
                    url = result.get(key, "")
                    if url and str(url).startswith("http"):
                        streams.append({"url": str(url), "kind": "teacher", "source": "GetVideoStreamInfo"})
                        source = "GetVideoStreamInfo"
                        break
        except Exception:
            pass

    # Strategy 5: Page scraping — fetch playback page, extract video sources
    if video_id and not streams:
        html = fetch_playback_page_html(ncut, video_id)
        if html:
            patterns = [
                (r'(https?://[^"\'\\s]+\\.m3u8[^"\'\\s]*)', "teacher"),
                (r'(https?://[^"\'\\s]+\\.mp4[^"\'\\s]*)', "teacher"),
                (r'<video[^>]+src="([^"]+)"', "teacher"),
                (r'<source[^>]+src="([^"]+)"', "teacher"),
                (r'videoUrl\\s*[=:]\\s*["\']([^"\']+)["\']', "teacher"),
                (r'playUrl\\s*[=:]\\s*["\']([^"\']+)["\']', "teacher"),
                (r'streamUrl\\s*[=:]\\s*["\']([^"\']+)["\']', "teacher"),
                (r'"playUrl"\\s*:\\s*"(https?://[^"]+)"', "teacher"),
                (r'"videoUrl"\\s*:\\s*"(https?://[^"]+)"', "teacher"),
                (r'"src"\\s*:\\s*"(https?://[^"]*(?:video|stream|play)[^"]*)"', "teacher"),
            ]
            found_urls: set[str] = set()
            for pattern, default_kind in patterns:
                for m in re.findall(pattern, html, re.IGNORECASE):
                    url = m.strip()
                    if url and url not in found_urls and not url.endswith((".js", ".css", ".png", ".jpg", ".ico")):
                        found_urls.add(url)
                        kind = "ppt" if "ppt" in url.lower() else default_kind
                        streams.append({"url": url, "kind": kind, "source": "page_scrape"})
            if streams:
                source = "page_scrape"

    # Strategy 6: Index.json — fetch CDN index to discover mp4 filenames
    if not streams and schedule_id and start_date:
        date_path = start_date.replace("-", "/")
        index_url = f"https://lubo.ncut.edu.cn:8083/bfvod1/{date_path}/{schedule_id}/1/Index.json"
        try:
            resp = ncut.session.get(index_url, timeout=15)
            if resp.status_code == 200 and resp.text:
                # Index.json is NOT valid JSON — it's a JS var statement: var Info={...}
                m = re.search(r'var\s+Info\s*=\s*(\{.*\})\s*;?\s*$', resp.text, re.DOTALL)
                if m:
                    info = json.loads(m.group(1))
                    video_files = []
                    for key in ("Video1", "Video2", "Video3", "VGA"):
                        entry = info.get(key, {})
                        src = entry.get("Src", "")
                        if src and src.endswith(".mp4"):
                            kind = "ppt" if key == "VGA" else "teacher"
                            video_files.append(
                                {"url": f"https://lubo.ncut.edu.cn:8083/bfvod1/{date_path}/{schedule_id}/1/{src}",
                                 "kind": kind, "source": "Index.json"}
                            )
                    # Also check key "File" for format hint
                    if video_files:
                        streams.extend(video_files)
                        source = "Index.json"
        except Exception:
            pass

    return {
        "streams": streams,
        "source": source or "none",
        "urls": {s["kind"]: s["url"] for s in streams},
    }


# --------------- Video Download ---------------

def download_video(url: str, output_path: Path, timeout: int = 1800) -> dict[str, Any]:
    """Download a video from a URL to a local file."""
    import shutil

    output_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.time()
    try:
        resp = requests.get(url, stream=True, timeout=120, headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/145.0.0.0 Safari/537.36"
            ),
            "Referer": NCUT_BASE + "/",
        })
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        downloaded = 0
        with open(output_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if time.time() - start > timeout:
                        return {"status": "timeout", "path": str(output_path),
                                "downloaded": downloaded, "total": total}
        elapsed = round(time.time() - start, 1)
        return {"status": "ok", "path": str(output_path),
                "size": downloaded, "elapsed_sec": elapsed}
    except Exception as exc:
        return {"status": "failed", "path": str(output_path), "error": str(exc)}


# --------------- Transcript & Diagnosis ---------------

def flatten_transcript(segments: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Normalize transcript segments to standard format."""
    merged = []
    seen: set[tuple[float, float, str]] = set()
    for item in segments:
        key = (item.get("begin_sec", 0), item.get("end_sec", 0), item.get("text", ""))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    merged.sort(key=lambda x: (x.get("begin_sec", 0)))
    text = "\n".join(item["text"] for item in merged if item.get("text"))
    return merged, text


def transcript_coverage_info(
    metadata: dict[str, Any], segments: list[dict[str, Any]]
) -> dict[str, Any]:
    """Compute transcript coverage."""
    duration_sec = float(metadata.get("duration", 0))
    last_sec = 0.0
    for item in segments:
        end = float(item.get("end_sec", item.get("begin_sec", 0)))
        last_sec = max(last_sec, end)
    ratio = (last_sec / duration_sec) if duration_sec > 0 else 0.0
    missing_sec = max(0.0, duration_sec - last_sec)
    insufficient = bool(
        segments and duration_sec >= 1800 and ratio < 0.35 and missing_sec >= 1800
    )
    return {
        "duration_sec": round(duration_sec, 2),
        "last_transcript_sec": round(last_sec, 2),
        "coverage_ratio": round(ratio, 4),
        "missing_tail_sec": round(missing_sec, 2),
        "insufficient": insufficient,
    }


def build_replay_diagnosis(
    metadata: dict[str, Any], segments: list[dict[str, Any]]
) -> dict[str, Any]:
    """Classify the replay into a diagnosis category."""
    coverage = transcript_coverage_info(metadata, segments)
    has_transcript = bool(segments)
    if not has_transcript:
        status = "waiting_transcript"
    elif coverage["insufficient"]:
        status = "partial_transcript"
    else:
        status = "transcript_only"
    return {
        "status": status,
        "has_transcript": has_transcript,
        "coverage": coverage,
    }


# --------------- Markdown Note / Semantic Rebuild ---------------

def build_semantic_rebuild_prompt(mode: str) -> str:
    """Build the semantic rebuild prompt for the agent."""
    concept_rule = (
        "- 只对经你确认的核心概念补 1 句面向学生的语境化解释，解释它在本节里起什么作用，不要写成教材式长定义。"
        if mode == "final-explained"
        else "- 只保留经你确认的核心概念，不额外扩写长解释。"
    )
    return "\n".join([
        "# Semantic Rebuild Prompt ({mode})",
        "",
        "请基于 `semantic_rebuild_input.json` 重写独立 Markdown 课次纪要，遵守以下约束：",
        "",
        "- 课程转写永远是唯一主来源；PPT 只作辅助校正。",
        "- 不要把 OCR 碎句或 ASR 噪声原样抄进正文。",
        "- 主线和内容纪要要像人类学生整理后的课程纪要，而不是关键词拼接。",
        "- 你是在写面向学生的完成稿，不是在写 seed note、诊断稿或给后续整理者看的说明。",
        "- 必须先读取 `references.transcript` 指向的完整转写，再写最终纪要。",
        "- 最终 Markdown 不得出现 `代表性表达`、`转写里比较能代表`、`转写分段`、`课堂讲解与主题推进`、`整理时建议` 等中间产物痕迹。",
        "- 每个主要时间段都要说明真实教学动作：定义、模型、论证、证明、例子、比较、案例讨论、政策解释、教师点评、作业、考试安排或课堂事务。",
        "- 必须捕捉高价值课堂信号：考试、作业、截止时间、提交格式、成绩占比、阅读要求、老师反复强调的重点、易错点、公式、定理、定义和例子。",
        "- 如果证据不足，把事项放进 `待核对`；不要把弱证据改写成确定结论。",
        concept_rule,
        "- 事务信息只写高置信度结论；不确定项放进 `待核对`。",
        "- 不要补出课程转写 / PPT / 教师流片段都没有支持的新结论。",
    ])


def write_semantic_rebuild_artifacts(
    output_dir: Path, packet: dict[str, Any], mode: str
) -> dict[str, str]:
    """Write semantic rebuild artifacts."""
    semantic_dir = output_dir / "semantic_rebuild"
    semantic_dir.mkdir(parents=True, exist_ok=True)
    packet_path = semantic_dir / "semantic_rebuild_input.json"
    prompt_path = semantic_dir / "semantic_rebuild_prompt.md"
    write_text(packet_path, json.dumps(packet, ensure_ascii=False, indent=2))
    write_text(prompt_path, build_semantic_rebuild_prompt(mode))
    return {
        "dir": str(semantic_dir),
        "input_path": str(packet_path),
        "prompt_path": str(prompt_path),
    }


# --------------- Transcript Analysis ---------------

def clean_transcript_line(text: str) -> str:
    line = re.sub(r"\s+", " ", str(text or "")).strip(" -:：;；,.，。")
    if not line or len(line) <= 1:
        return ""
    if line in {"谢谢", "谢谢大家", "对吧", "嗯", "啊", "好"}:
        return ""
    return line


def transcript_lines_in_range(
    segments: list[dict[str, Any]], start_sec: float, end_sec: float, limit: int = 18
) -> list[str]:
    selected: list[str] = []
    if end_sec <= start_sec:
        end_sec = start_sec + 600
    for item in segments:
        try:
            begin = float(item.get("begin_sec") or 0)
        except (TypeError, ValueError):
            begin = 0
        if begin < max(0.0, start_sec - 12) or begin > end_sec + 12:
            continue
        text = clean_transcript_line(item.get("text", ""))
        if not text:
            continue
        selected.append(text)
        if len(selected) >= limit:
            break
    return unique_keep_order(selected)


def unique_keep_order(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def transcript_overview_payload(segments: list[dict[str, Any]]) -> dict[str, Any]:
    first_sec = 0.0
    last_sec = 0.0
    for item in segments:
        try:
            begin_sec = float(item.get("begin_sec") or 0)
            end_sec = float(item.get("end_sec") or begin_sec)
        except (TypeError, ValueError):
            begin_sec = 0.0
            end_sec = 0.0
        if first_sec == 0.0 and begin_sec > 0:
            first_sec = begin_sec
        last_sec = max(last_sec, begin_sec, end_sec)
    return {
        "segment_count": len(segments),
        "first_sec": round(first_sec, 2),
        "last_sec": round(last_sec, 2),
        "evidence_policy": "Read transcript.txt for semantic reconstruction; do not quote packet evidence into final notes.",
    }


def transcript_mentions(lines: list[str], keywords: list[str]) -> bool:
    joined = " ".join(lines)
    return any(keyword in joined for keyword in keywords)


PRESENTATION_KEYWORDS = [
    "汇报", "汇报人", "展示", "我们组", "同学", "点评", "小组",
]
UI_NOISE_TOKENS = [
    "新建", "模板", "单页", "字体", "形状", "排列", "保存到",
    "粘贴", "加载项", "剪贴板", "pdf转换", "powerpoint",
    "officeplus", "chatgpt", "百度网盘",
]


def infer_section_role(section: dict[str, Any], transcript_lines: list[str]) -> str:
    text_parts = [str(section.get("title") or "")]
    text_parts.extend(str(item) for item in section.get("headings", []))
    text_parts.extend(str(item) for item in section.get("points", []))
    text_parts.extend(transcript_lines)
    text = " ".join(text_parts)
    presentation_hits = sum(text.count(keyword) for keyword in PRESENTATION_KEYWORDS)
    ui_noise_hits = sum(text.lower().count(token.lower()) for token in UI_NOISE_TOKENS)
    if "汇报人" in text or presentation_hits >= 3:
        return "presentation"
    if ui_noise_hits >= 4:
        return "presentation"
    if any(keyword in text for keyword in ["作业", "考试", "考核", "通知", "截止"]):
        return "logistics"
    return "lecture"


def display_section_title(section: dict[str, Any]) -> str:
    if section.get("role") == "presentation":
        return "课堂展示与教师点评"
    if section.get("kind") == "transcript_topic":
        index = section.get("display_index")
        if index:
            return f"课堂讲解与主题推进 {index}"
        return "课堂讲解与主题推进"
    return str(section.get("title") or "")


def section_kind_from_heading(heading: str) -> str:
    if any(token in heading for token in ["课程简介", "课程定位", "学习方式", "课程安排", "为什么要学"]):
        return "course_design"
    if any(token in heading for token in ["简介", "导论", "是什么"]):
        return "intro"
    if any(token in heading for token in ["基础", "背景", "回顾", "预备知识", "定义", "概念", "原理"]):
        return "foundations"
    if any(token in heading for token in ["方法", "推导", "证明", "构造", "性质", "分析", "实现", "设计"]):
        return "inference"
    if any(token in heading.lower() for token in ["example"]) or any(token in heading for token in ["实例", "案例"]):
        return "example"
    if any(token in heading for token in ["一般过程", "流程", "步骤", "框架", "思路"]):
        return "workflow"
    return "generic"


def final_section_title(kind: str, heading: str) -> str:
    mapping = {
        "intro": "本节主题与问题背景",
        "course_design": "课程定位与学习安排",
        "foundations": "本节涉及的基础概念与背景",
        "inference": "主要方法与推导思路",
        "example": "例子与应用场景",
        "workflow": "方法流程与整体框架",
    }
    return mapping.get(kind, heading)


def build_final_sections(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    for group in groups:
        kind = section_kind_from_heading(group["heading"])
        title = final_section_title(kind, group["heading"])
        if sections and sections[-1]["title"] == title:
            section = sections[-1]
            section["end_sec"] = group.get("end_sec", section["end_sec"])
            section["headings"] = unique_keep_order(section["headings"] + [group["heading"]])
            section["points"] = unique_keep_order(section["points"] + group.get("points", []))
            continue
        sections.append({
            "kind": kind,
            "title": title,
            "start_sec": group.get("start_sec", 0),
            "end_sec": group.get("end_sec", 0),
            "headings": [group["heading"]],
            "points": list(group.get("points", [])),
        })
    return sections


def build_transcript_fallback_sections(
    segments: list[dict[str, Any]], transcript_text: str
) -> list[dict[str, Any]]:
    text = transcript_text or "\n".join(str(item.get("text", "")) for item in segments)
    if not text.strip():
        return []
    cleaned_segments = []
    for item in segments:
        line = clean_transcript_line(item.get("text", ""))
        if not line:
            continue
        cleaned_segments.append({**item, "clean_text": line})
    if not cleaned_segments:
        return []
    chunk_count = min(6, max(2, (len(cleaned_segments) + 9) // 10))
    chunk_size = max(1, (len(cleaned_segments) + chunk_count - 1) // chunk_count)
    sections: list[dict[str, Any]] = []
    for index, start in enumerate(range(0, len(cleaned_segments), chunk_size), start=1):
        chunk = cleaned_segments[start : start + chunk_size]
        if not chunk:
            continue
        start_sec = float(chunk[0].get("begin_sec") or 0)
        end_sec = float(chunk[-1].get("end_sec") or chunk[-1].get("begin_sec") or start_sec)
        sections.append({
            "kind": "transcript_topic",
            "title": f"转写分段{index}",
            "source_title": f"转写分段{index}",
            "display_index": index,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "headings": [f"转写分段{index}"],
            "points": [],
        })
    return sections


def build_final_mainline(sections: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for section in sections[:6]:
        role = section.get("role", "lecture")
        if role == "presentation":
            lines.append("这一段以课堂展示和教师点评为主，整理时应区分展示材料、老师评价和课程正式结论。")
            continue
        if role == "logistics":
            lines.append("这一段夹带了课程事务或组织安排，知识内容和事务信息应分开记录。")
            continue
        kind = section["kind"]
        if kind == "intro":
            lines.append("先交代本节要解决的核心问题，以及这部分内容在整门课中的位置。")
        elif kind == "course_design":
            lines.append("说明课程安排、学习方式或这节课的组织方式，帮助读者把后续内容放回教学上下文。")
        elif kind == "foundations":
            lines.append("回顾理解后续内容所需的基础概念、定义和背景。")
        elif kind == "inference":
            lines.append("整理老师在这一段真正推进的方法、推导思路或关键结论。")
        elif kind == "example":
            lines.append("用例子或应用场景解释抽象概念为什么重要。")
        elif kind == "workflow":
            lines.append("把零散内容收束成更完整的流程、框架或方法链。")
        elif kind == "transcript_topic":
            lines.append("这一段以老师连续讲解为主，正式主线应结合整节课程转写和课程上下文来重建。")
        else:
            lines.append(f"围绕 [{section['title']}] 整理本节对应的教学段落。")
    return unique_keep_order(lines)


def render_final_section_bullets(section: dict[str, Any], transcript_lines: list[str]) -> list[str]:
    role = section.get("role", "lecture")
    if role == "presentation":
        return [
            "这一段以学生展示和老师即时点评为主，不宜把展示材料里的标题、软件界面或个别案例细节直接当成课程概念。",
            "整理时应优先提炼老师借展示反复强调的方法判断、比较标准或限制条件，而不是逐页复述展示内容。",
        ]
    if role == "logistics":
        return ["这一段主要涉及课程事务或组织安排，应与正式知识主线分开记录。"]
    kind = section["kind"]
    bullets: list[str] = []
    if kind == "intro":
        bullets.append("老师先交代这一部分内容为什么重要，以及它在整门课中的作用。")
        if transcript_mentions(transcript_lines, ["背景", "动机", "问题"]):
            bullets.append("从转写看，这一段更偏背景说明和问题引入，而不是直接进入细节证明。")
        return bullets
    if kind == "course_design":
        bullets.append("这一段主要在说明课程安排、学习方式或本节课的组织方式。")
        if transcript_mentions(transcript_lines, ["案例", "讨论", "交流"]):
            bullets.append("老师提到这部分内容会结合案例、讨论或交流，不会只停留在板书或定义层面。")
        if transcript_mentions(transcript_lines, ["作业", "考核", "考试"]):
            bullets.append("这一段还夹带了一些课程事务信息，后续整理时应和知识内容分开记录。")
        return bullets
    if kind == "foundations":
        bullets.append("这一段主要在回顾后续内容所需的基本概念、定义或背景知识。")
        bullets.append("它的作用更像搭建统一语言，为后面的正式方法或结论做准备。")
        return bullets
    if kind == "inference":
        bullets.append("这一段开始进入方法本体，重点是弄清老师到底在构造什么对象、推进什么论证。")
        bullets.append("整理时应优先保留方法主线和关键结论，而不是机械抄录零散术语。")
        if transcript_mentions(transcript_lines, ["证明", "推导", "构造", "性质"]):
            bullets.append("从转写看，这里带有明显的推导或性质分析成分，后续重写时要把逻辑链说明白。")
        return bullets
    if kind == "example":
        bullets.append("老师用具体例子或应用场景帮助学生理解抽象概念如何落地。")
        bullets.append('这段更适合提炼"例子说明了什么"，而不是逐句复述情境细节。')
        return bullets
    if kind == "workflow":
        bullets.append("这一段把前面的零散内容收束成更清晰的步骤、流程或总体框架。")
        bullets.append('整理时应突出"先做什么、再做什么、为什么这样连接"，而不是简单罗列标题。')
        return bullets
    if kind == "transcript_topic":
        bullets.append("这一段以老师连续讲解为主，整理时应结合前后时段重建真正推进的问题、方法或结论。")
        bullets.append("这里保留时间范围，便于后续语义重建、回听和与课程上下文对齐。")
        return bullets
    sec_title = section.get("title", "")
    bullets.append("这一段主要围绕 [" + str(sec_title) + "] 展开。")
    if section.get("points"):
        bullets.append(f"从 PPT 看，核心点包括：{'、'.join(section['points'][:3])}。")
    if transcript_lines:
        bullets.append("转写显示，这一段更多是在口头解释 [" + str(sec_title) + "] 为什么重要，而不只是罗列结论。")
    return bullets


def append_transcript_tail_section_if_needed(
    sections: list[dict[str, Any]], segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not sections or not segments:
        return sections
    non_presentation = [s for s in sections if s.get("role") != "presentation"]
    if non_presentation:
        return sections
    last_section_end = max(float(s.get("end_sec", 0)) for s in sections)
    transcript_end = max(float(item.get("end_sec") or item.get("begin_sec") or 0) for item in segments)
    if transcript_end - last_section_end < 1800:
        return sections
    tail_start = last_section_end + 30
    sections.append({
        "kind": "inference",
        "title": "老师后续讲解与方法推进",
        "display_title": "老师后续讲解与方法推进",
        "role": "lecture",
        "start_sec": tail_start,
        "end_sec": transcript_end,
        "headings": ["老师后续讲解与方法推进"],
        "points": [],
    })
    return sections


def build_replay_affairs_summary(transcript_text: str) -> dict[str, list[str]]:
    text = transcript_text or ""
    assignment: list[str] = []
    exam: list[str] = []
    arrangement: list[str] = []
    notice: list[str] = []

    if "大作业" in text:
        assignment.append("转写里可以较稳定地确认：课程会有一项大作业。")
    if not assignment:
        assignment.append("当前未从转写中识别出稳定的作业信息。")

    if any(keyword in text for keyword in ["课堂考试", "考试内容", "考核"]):
        exam.append("这一段转写噪声较大，暂时不把具体考试形式写死。")
        exam.append("目前只能保守记为：课程考核不止一种形式，后面还会进一步明确课堂考核或阶段性考核安排。")
    if not exam:
        exam.append("当前未从转写中识别出稳定的考试安排。")

    if any(keyword in text for keyword in ["案例分析", "案例", "讨论", "交流"]):
        arrangement.append("老师提到课程中会穿插案例分析、讨论或交流环节。")
    if any(keyword in text for keyword in ["实验", "展示", "汇报", "延伸"]):
        arrangement.append("转写显示课程可能还包含展示、实验或延伸讨论等安排，具体以后续课堂说明为准。")
    if not arrangement:
        arrangement.append("当前未从转写中识别出稳定的课程安排信息。")

    if "下周" in text and "小教室" in text:
        notice.append("转写里提到下周换到更适合交流的小教室上课，但这类行政安排最好以后续课程页面或教师口头说明再确认一次。")
    if not notice:
        notice.append("当前未从转写中识别出稳定的课程通知。")

    return {"assignment": assignment, "exam": exam, "arrangement": arrangement, "notice": notice}


def build_final_review_items(transcript_text: str, sections: list[dict[str, Any]], has_ppt_outline: bool) -> list[str]:
    text = transcript_text or ""
    review_items: list[str] = []
    if "大作业" in text or any(keyword in text for keyword in ["考试", "考核"]):
        review_items.append('课程考核细节的转写噪声较大，目前只能较确定地看出"有一项大作业"，其余比例和形式需回看确认。')
    review_items.append("这份纪要的章节边界和主线判断应始终以课程转写为准；如果有 PPT，也只能作为术语、标题、公式符号和事务截图的辅助参考。")
    if any(keyword in text for keyword in ["讨论", "案例", "交流"]):
        review_items.append("课堂上提到会安排讨论与案例分析，但这类课程安排通常比知识细节更值得后续继续跟踪。")
    if not review_items:
        review_items.append("当前未发现必须立刻复核的事务信息。")
    return review_items


def summary_coverage_info(
    segments: list[dict[str, Any]], sections: list[dict[str, Any]],
) -> dict[str, Any]:
    last_transcript_sec = 0.0
    for item in segments:
        try:
            end_sec = float(item.get("end_sec") or item.get("begin_sec") or 0)
        except (TypeError, ValueError):
            end_sec = 0.0
        last_transcript_sec = max(last_transcript_sec, end_sec)
    if not segments or not sections or last_transcript_sec <= 0:
        return {
            "covered_until_sec": 0.0, "coverage_ratio": 0.0,
            "max_internal_gap_sec": 0.0, "missing_tail_sec": round(last_transcript_sec, 2),
            "insufficient": True,
        }
    ordered = sorted(
        ({"start_sec": float(s.get("start_sec", 0) or 0), "end_sec": float(s.get("end_sec", 0) or 0)}
         for s in sections),
        key=lambda item: item["start_sec"],
    )
    covered_until = max(item["end_sec"] for item in ordered)
    max_gap_sec = 0.0
    previous_end = 0.0
    for item in ordered:
        max_gap_sec = max(max_gap_sec, max(0.0, item["start_sec"] - previous_end))
        previous_end = max(previous_end, item["end_sec"])
    missing_tail_sec = max(0.0, last_transcript_sec - covered_until)
    coverage_ratio = covered_until / last_transcript_sec if last_transcript_sec > 0 else 0.0
    insufficient = bool(coverage_ratio < 0.85 or missing_tail_sec >= 900 or max_gap_sec >= 900)
    return {
        "covered_until_sec": round(covered_until, 2),
        "coverage_ratio": round(coverage_ratio, 4),
        "max_internal_gap_sec": round(max_gap_sec, 2),
        "missing_tail_sec": round(missing_tail_sec, 2),
        "insufficient": insufficient,
    }


# --------------- Markdown Note Builder ---------------

def build_markdown_note(
    output_dir: Path,
    metadata: dict[str, Any],
    transcript_segments: list[dict[str, Any]],
    transcript_text: str,
    mode: str = "final",
) -> tuple[str, dict[str, str]]:
    diagnosis = metadata.get("replay_diagnosis", build_replay_diagnosis(metadata, transcript_segments))
    coverage = diagnosis.get("coverage", transcript_coverage_info(metadata, transcript_segments))
    date = lesson_date_from_timestamp(metadata.get("start_at", 0))
    sub_title = str(metadata.get("sub_title") or metadata.get("video_id") or "课次").replace("  ", " ").strip()
    title_parts = [date, str(metadata.get("course_title") or "").strip(), sub_title]
    title = " ".join(part for part in title_parts if part)

    # ── Waiting transcript ──
    if diagnosis.get("status") == "waiting_transcript":
        lines = [
            "---",
            'source: "ncut-classroom-summarizer"',
            f'course_title: "{str(metadata.get("course_title") or "").replace(chr(34), chr(92)+chr(34))}"',
            f'sub_title: "{sub_title.replace(chr(34), chr(92)+chr(34))}"',
            f'video_id: "{str(metadata.get("video_id") or "")}"',
            f'date: "{date}"',
            'replay_diagnosis: "waiting_transcript"',
            "---",
            "",
            f"# {title}",
            "",
            "## 当前判断",
            "",
            "- 平台当前还没有提供可用 transcript，因此不能正式重建课次纪要。",
            "",
            "## 建议处理",
            "",
            "- 先等待更完整的课程材料，再重跑正式重建。",
            "- 如果必须现在推进，应改成人工语义重写，而不是直接接受脚本输出。",
        ]
        return "\n".join(lines), {}

    # ── Partial transcript ──
    if diagnosis.get("status") == "partial_transcript":
        start_text = format_seconds(coverage.get("last_transcript_sec", 0))
        duration_text = format_seconds(coverage.get("duration_sec", 0))
        lines = [
            "---",
            'source: "ncut-classroom-summarizer"',
            f'course_title: "{str(metadata.get("course_title") or "").replace(chr(34), chr(92)+chr(34))}"',
            f'sub_title: "{sub_title.replace(chr(34), chr(92)+chr(34))}"',
            f'video_id: "{str(metadata.get("video_id") or "")}"',
            f'date: "{date}"',
            "partial_transcript_diagnostic: true",
            f'transcript_coverage_ratio: {coverage.get("coverage_ratio", 0)}',
            "---",
            "",
            f"# {title}",
            "",
            "## 当前判断",
            "",
            f"- 当前 transcript 只覆盖到约 `{start_text}`，而整节课时长约 `{duration_text}`，覆盖率约 `{coverage.get('coverage_ratio', 0):.0%}`。",
            "- 这类原料条件下不能直接把自动生成结果当成正式纪要。",
            "",
            "## 建议处理",
            "",
            "- 先等待更完整的 transcript，再重跑正式重建。",
            "- 如果必须现在推进，应改成人工语义重写，而不是直接接受自动输出。",
            "",
            "## 可追溯原料",
            "",
            "- `metadata.json`：课次元信息、回放流链接。",
            "- `transcript.txt`：当前平台给出的 ASR 文本。",
            "- `transcript.json`：逐段转写及时间戳。",
        ]
        return "\n".join(lines), {}

    # ── Full transcript: build sections ──
    sections = build_transcript_fallback_sections(transcript_segments, transcript_text)
    section_contexts: list[tuple[dict[str, Any], list[str]]] = []
    for section in sections:
        t_lines = transcript_lines_in_range(
            transcript_segments, float(section.get("start_sec", 0)), float(section.get("end_sec", 0))
        )
        section["role"] = infer_section_role(section, t_lines)
        section["display_title"] = display_section_title(section)
        section_contexts.append((section, t_lines))
    sections = append_transcript_tail_section_if_needed(sections, transcript_segments)
    section_contexts = []
    for section in sections:
        t_lines = transcript_lines_in_range(
            transcript_segments, float(section.get("start_sec", 0)), float(section.get("end_sec", 0))
        )
        section.setdefault("role", infer_section_role(section, t_lines))
        section.setdefault("display_title", display_section_title(section))
        section_contexts.append((section, t_lines))

    affairs = build_replay_affairs_summary(transcript_text)
    review_items = build_final_review_items(transcript_text, sections, False)
    sum_coverage = summary_coverage_info(transcript_segments, sections)

    if sum_coverage["insufficient"]:
        start_text = format_seconds(sum_coverage.get("covered_until_sec", 0))
        transcript_end_text = format_seconds(diagnosis["coverage"].get("last_transcript_sec", 0))
        lines = [
            "---",
            'source: "ncut-classroom-summarizer"',
            f'course_title: "{str(metadata.get("course_title") or "").replace(chr(34), chr(92)+chr(34))}"',
            f'sub_title: "{sub_title.replace(chr(34), chr(92)+chr(34))}"',
            f'video_id: "{str(metadata.get("video_id") or "")}"',
            f'date: "{date}"',
            'replay_diagnosis: "needs_review"',
            "summary_coverage_diagnostic: true",
            f'summary_coverage_ratio: {sum_coverage.get("coverage_ratio", 0)}',
            "---",
            "",
            f"# {title}",
            "",
            "## 当前判断",
            "",
            f"- transcript 本身可用，但当前摘要只稳定覆盖到约 `{start_text}`，而 transcript 已覆盖到约 `{transcript_end_text}`。",
            f"- 摘要覆盖率约 `{sum_coverage.get('coverage_ratio', 0):.0%}`，不能把当前 seed note 当成 final note。",
            "- 这时应进入人工/agent 语义重建或继续补强 transcript 理解，而不是直接接受脚本输出。",
            "",
            "## 可追溯原料",
            "",
            "- `metadata.json`：课次元信息和回放流链接。",
            "- `transcript.txt`：完整 transcript 文本。",
            "- `transcript.json`：逐段 transcript 时间戳。",
        ]
        return "\n".join(lines), {}

    # ── Build final note ──
    semantic_artifacts: dict[str, str] = {}
    section_payloads: list[dict[str, Any]] = []
    transcript_overview = transcript_overview_payload(transcript_segments)
    playback_urls = metadata.get("playback_urls", {}) if isinstance(metadata.get("playback_urls"), dict) else {}

    lines = [
        "---",
        'source: "ncut-classroom-summarizer"',
        f'course_title: "{str(metadata.get("course_title") or "").replace(chr(34), chr(92)+chr(34))}"',
        f'sub_title: "{sub_title.replace(chr(34), chr(92)+chr(34))}"',
        f'video_id: "{str(metadata.get("video_id") or "")}"',
        f'date: "{date}"',
        f'preferred_stream: "{str(metadata.get("preferred_stream") or "teacher")}"',
        f'has_transcript: {"true" if metadata.get("has_transcript") else "false"}',
        f'markdown_note_mode: "{mode}"',
        "---",
        "",
        f"# {title}",
        "",
        "## 元信息",
        "",
        f"- 课程：{metadata.get('course_title', '')}",
        f"- 节次：{sub_title}",
        f"- 日期：{date or '待补充'}",
        f"- 任课教师：{metadata.get('lecturer_name', '') or '待补充'}",
        f"- 平台：ncut.smartclass.cn",
    ]
    if playback_urls.get("teacher"):
        lines.append(f"- 教师视频：<{playback_urls['teacher']}>")
    if playback_urls.get("ppt"):
        lines.append(f"- PPT 视频：<{playback_urls['ppt']}>")

    lines.extend(["", "## 本节主线", ""])
    mainline = build_final_mainline(sections)
    if mainline:
        lines.extend(f"- {item}" for item in mainline)
    else:
        lines.append("- 当前转写材料还不足以稳定重建这一节的教学主线。")

    lines.extend(["", "## 内容纪要", ""])
    if section_contexts:
        for section, t_lines in section_contexts:
            lines.append(f"### {section['display_title']}")
            lines.append("")
            start_text = format_seconds(section.get("start_sec", 0))
            end_text = format_seconds(section.get("end_sec", 0))
            if start_text and end_text and start_text != end_text:
                lines.append(f"时间参考：约 `{start_text}-{end_text}`")
                lines.append("")
            for bullet in render_final_section_bullets(section, t_lines):
                lines.append(f"- {bullet}")
            lines.append("")
            section_payloads.append({
                "kind": section.get("kind", ""),
                "role": section.get("role", "lecture"),
                "title": section["display_title"],
                "source_title": section["title"],
                "start_sec": float(section.get("start_sec", 0)),
                "end_sec": float(section.get("end_sec", 0)),
                "time_range": f"{start_text}-{end_text}" if start_text and end_text else start_text or end_text or "",
                "evidence_policy": "Use this only as a time window. Read transcript.txt before writing; do not quote raw ASR snippets.",
            })
    else:
        lines.extend(["- 当前材料还不足以稳定重建更完整的纪要。", ""])

    lines.extend(["## 课程事务", "", "### 作业", ""])
    lines.extend(f"- {item}" for item in affairs["assignment"])
    lines.extend(["", "### 考试", ""])
    lines.extend(f"- {item}" for item in affairs["exam"])
    lines.extend(["", "### 课程安排", ""])
    lines.extend(f"- {item}" for item in affairs["arrangement"])
    lines.extend(["", "### 通知", ""])
    lines.extend(f"- {item}" for item in affairs["notice"])

    lines.extend(["", "## 待核对", ""])
    lines.extend(f"- {item}" for item in review_items)

    lines.extend([
        "",
        "## 可追溯原料",
        "",
        "- `metadata.json`：课次元信息、回放流链接。",
        "- `transcript.txt`：合并后的 ASR 文本。",
        "- `transcript.json`：逐段转写及时间戳。",
    ])

    if mode in {"final-lite", "final-explained"}:
        semantic_packet = {
            "mode": mode,
            "course_title": str(metadata.get("course_title") or ""),
            "lesson_title": title,
            "output_dir": str(output_dir),
            "metadata": {
                "date": date,
                "sub_title": sub_title,
                "video_id": str(metadata.get("video_id") or ""),
                "preferred_stream": str(metadata.get("preferred_stream") or "teacher"),
                "source_url": str(metadata.get("source_url") or ""),
                "has_ppt_outline": False,
                "source_profile": diagnosis.get("status", ""),
                "section_strategy": "transcript_topic",
            },
            "constraints": {
                "transcript_first": True,
                "ppt_assisted": True,
                "keep_uncertainty_explicit": True,
                "allow_short_concept_explanations": mode == "final-explained",
            },
            "transcript_overview": transcript_overview,
            "sections": section_payloads,
            "affairs": affairs,
            "review_items": review_items,
            "replay_diagnosis": diagnosis,
            "references": {
                "metadata": str(output_dir / "metadata.json"),
                "transcript": str(output_dir / "transcript.txt"),
            },
        }
        semantic_artifacts = write_semantic_rebuild_artifacts(output_dir, semantic_packet, mode)
        lines.extend([
            f"- `semantic_rebuild/semantic_rebuild_input.json`：语义重建输入包。",
            f"- `semantic_rebuild/semantic_rebuild_prompt.md`：语义重建提示。",
        ])

    return "\n".join(lines), semantic_artifacts


def export_markdown_note(
    output_dir: Path,
    metadata: dict[str, Any],
    transcript_segments: list[dict[str, Any]],
    transcript_text: str,
    note_path: Path,
    mode: str,
) -> dict[str, Any]:
    packet_mode = "final-explained" if mode == "final" else mode
    body, semantic_artifacts = build_markdown_note(
        output_dir, metadata, transcript_segments, transcript_text, packet_mode
    )
    coverage = metadata.get("transcript_coverage", {})
    diagnostic = bool(isinstance(coverage, dict) and coverage.get("insufficient"))
    if mode in {"final", "final-lite", "final-explained"}:
        if note_path.exists():
            note_path.unlink()
        return {
            "status": "pending_semantic",
            "note_path": str(note_path),
            "markdown_note_mode": mode,
            "has_semantic_rebuild_packet": bool(semantic_artifacts),
            "semantic_rebuild_input": semantic_artifacts.get("input_path", ""),
            "quality_gate": "final_note_must_be_written_by_agent_and_pass_validate_final_note",
            "transcript_coverage": coverage,
        }
    quality_issues = validate_markdown_text(body)
    if quality_issues:
        if note_path.exists():
            note_path.unlink()
        return {
            "status": "blocked_by_quality_gate",
            "note_path": str(note_path),
            "markdown_note_mode": mode,
            "quality_issues": quality_issues,
            "transcript_coverage": coverage,
        }
    write_text(note_path, body)
    return {
        "status": "partial_transcript_diagnostic" if diagnostic else "ok",
        "note_path": str(note_path),
        "markdown_note_mode": mode,
        "has_semantic_rebuild_packet": bool(semantic_artifacts),
        "semantic_rebuild_input": semantic_artifacts.get("input_path", ""),
        "transcript_coverage": coverage,
    }


# --------------- Main Extraction ---------------

def extract_ppt_outline(output_dir: Path, ppt_video_url: str) -> dict[str, Any]:
    """Run PPT outline extraction as a subprocess."""
    import subprocess as sp
    outline_dir = output_dir / "ppt_outline"
    cmd = [
        sys.executable,
        str(PPT_OUTLINE_SCRIPT),
        "--video", ppt_video_url,
        "--output-dir", str(outline_dir),
    ]
    result = sp.run(cmd, check=False, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", env=utf8_env())
    if result.returncode != 0:
        return {
            "status": "failed",
            "outline_dir": str(outline_dir),
            "error": result.stderr.strip() or f"exit code {result.returncode}",
        }
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {"status": "failed", "outline_dir": str(outline_dir),
                    "error": "non-JSON output"}
    else:
        payload["outline_dir"] = str(outline_dir)
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract NCUT smartclass video metadata, transcript, and generate course notes."
    )
    parser.add_argument("url", help="NCUT video URL or videoID")
    parser.add_argument("--output-dir", default="ncut_output",
                        help="Directory to write extracted files")
    parser.add_argument(
        "--browser-runtime-auth", action="store_true",
        help="Launch a browser window for CAS SSO login if no cached session exists"
    )
    parser.add_argument(
        "--browser-runtime-profile-dir", default=str(RUNTIME_BROWSER_PROFILE),
        help="Persistent profile directory for browser runtime auth"
    )
    parser.add_argument(
        "--browser-login-timeout", type=int, default=180,
        help="Seconds to wait for CAS SSO login in browser window"
    )
    parser.add_argument(
        "--export-markdown-note", action="store_true",
        help="Export a standalone Markdown lesson note"
    )
    parser.add_argument(
        "--markdown-note-file", default="",
        help="Optional Markdown note path"
    )
    parser.add_argument(
        "--markdown-note-mode",
        choices=["final", "final-lite", "final-explained"],
        default="final-explained",
        help="Standalone Markdown note mode"
    )
    parser.add_argument(
        "--extract-ppt-outline", action="store_true",
        help="Extract PPT outline when available"
    )
    parser.add_argument(
        "--preferred-stream", choices=["teacher", "ppt", "auto"],
        default="teacher",
        help="Preferred video stream for download/PPT extraction"
    )
    parser.add_argument(
        "--download-video", action="store_true",
        help="Download the replay video"
    )
    return parser.parse_args()


def main() -> None:
    configure_utf8_stdio()
    args = parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Parse the input URL
    ids = parse_ncut_url(args.url)
    if not ids:
        # Treat the input as a raw videoID or NewId
        if re.match(r"^\d+$", args.url.strip()):
            ids["video_id"] = args.url.strip()
        elif re.match(r"^[a-fA-F0-9]{32}$", args.url.strip()):
            ids["new_id"] = args.url.strip()
        else:
            raise SystemExit(
                f"Could not parse NCUT URL: {args.url}\n"
                "Expected: a URL containing videoID=... or NewId=..., "
                "or a direct numeric videoID / 32-char hex GUID."
            )

    # Build authenticated session
    ncut = build_session(
        allow_runtime_auth=args.browser_runtime_auth,
        runtime_profile_dir=Path(args.browser_runtime_profile_dir),
        runtime_login_timeout=args.browser_login_timeout,
    )

    # Get user info
    user_info = get_current_user(ncut)
    print(f"[DEBUG] user_info: {json.dumps(user_info, ensure_ascii=False)[:300]}")
    if not user_info:
        raise SystemExit(
            "Authentication failed — session is invalid or expired.\n"
            "Rerun with --browser-runtime-auth to re-login via browser."
        )
    # Case-insensitive field lookup for user name
    _name_keys = ["name", "Name", "userName", "UserName", "nickname", "Nickname", "nickName"]
    user_name = ""
    for k in list(user_info.keys()):
        if k.lower() in {"name", "username", "nickname"}:
            user_name = str(user_info[k] or "")
            break

    # Fetch video detail info
    new_id = ids.get("new_id", "")
    video_id = ids.get("video_id", "")
    course_id = ids.get("course_id", "")

    video_detail: dict[str, Any] = {}
    if new_id:
        video_detail = fetch_video_detail(ncut, new_id)
        print(f"[DEBUG] fetch_video_detail(new_id={new_id}): keys={list(video_detail.keys()) if video_detail else 'EMPTY'}")
    elif video_id:
        # Try to get the GUID from user view info or video list
        view_info = fetch_user_view_info(ncut, video_id)
        print(f"[DEBUG] fetch_user_view_info(video_id={video_id}): keys={list(view_info.keys()) if view_info else 'EMPTY'} | raw_sample={json.dumps(view_info, ensure_ascii=False)[:500]}")
        # Search video list across multiple pages to find full metadata
        for page in range(1, 6):
            items = fetch_video_list(ncut, course_id, page=page, page_size=100)
            print(f"[DEBUG] fetch_video_list(course_id='{course_id}', page={page}): got {len(items)} items")
            if not items:
                break
            if page == 1:
                print(f"[DEBUG] first item keys: {list(items[0].keys())}")
                print(f"[DEBUG] first item sample: {json.dumps(items[0], ensure_ascii=False)[:500]}")
            found = False
            for item in items:
                if str(item.get("videoID", item.get("VideoID", item.get("id", "")))) == video_id:
                    video_detail = item
                    print(f"[DEBUG] Matched video on page {page}!")
                    found = True
                    break
            if found:
                break
        # Fallback: use view_info (playback progress only)
        if not video_detail:
            video_detail = view_info

    print(f"[DEBUG] video_detail final keys: {list(video_detail.keys()) if video_detail else 'EMPTY'}")
    print(f"[DEBUG] video_detail sample: {json.dumps(video_detail, ensure_ascii=False)[:800]}")

    if not video_detail:
        raise SystemExit("Could not fetch video details. Check the video ID or URL.")

    # Extract metadata fields (NCUT response format is field-name-case-agnostic)
    def get_field(obj: dict[str, Any], *names: str) -> Any:
        for name in names:
            val = obj.get(name)
            if val is not None:
                return val
            # Also try lowerCamelCase and snake_case variants
            for key in list(obj.keys()):
                if key.lower() == name.lower():
                    return obj[key]
        return None

    course_title = get_field(video_detail, "course_title", "CourseTitle", "courseName",
                             "CourseName", "course_name")
    video_title = get_field(video_detail, "sub_title", "SubTitle", "title", "Title",
                            "videoTitle", "VideoTitle", "video_name", "VideoName")
    lecturer = get_field(video_detail, "lecturer_name", "LecturerName", "teacherName",
                         "TeacherName", "Teachers", "teachers", "teacher", "Teacher",
                         "lecturer", "Lecturer")
    duration = get_field(video_detail, "duration", "Duration", "videoDuration", "VideoDuration")
    start_at = get_field(video_detail, "start_at", "StartAt", "startTime", "StartTime",
                         "class_begin", "ClassBegin", "createTime", "CreateTime")
    video_guid = get_field(video_detail, "new_id", "NewId", "NewID", "newId",
                           "videoGuid", "VideoGuid", "guid", "Guid")

    # Fall back to the parsed ID
    if not video_guid:
        video_guid = new_id
    # If we have neither GUID nor videoID, try the other
    if not video_id:
        video_id = str(get_field(video_detail, "videoID", "VideoID", "id", "ID") or "")

    # Build the video GUID from the detail response if needed
    if not video_guid:
        video_guid = str(get_field(video_detail, "id", "ID", "guid", "Guid", "newId", "NewId") or "")
    # Extract schedule_id and start_date for CDN URL construction
    schedule_id = str(get_field(video_detail, "scheduleID", "ScheduleID", "schedule_id", "ScheduleId") or "")
    start_date = str(get_field(video_detail, "startTime", "StartTime", "start_time", "StartAt", "start_at") or "")[:10]

    # Extract course ID from video detail if not provided
    if not course_id:
        course_id = str(get_field(video_detail, "courseID", "CourseID", "courseId", "course_id") or "")

    # ── Video Stream URL Discovery ──
    playback_urls: dict[str, str] = {}
    stream_discovery: dict[str, Any] = {"streams": [], "source": "none", "urls": {}}

    # Phase 1: Try video_detail fields (fast path)
    video_url = get_field(video_detail, "video_url", "VideoUrl", "playUrl", "PlayUrl",
                          "playbackUrl", "PlaybackUrl", "url", "Url", "playback_url",
                          "PlaybackUrl", "filePath", "FilePath")
    if video_url:
        playback_urls["teacher"] = str(video_url)

    ppt_url = get_field(video_detail, "ppt_video_url", "PptVideoUrl", "pptUrl",
                        "PptUrl", "pptPlayUrl", "PptPlayUrl")
    if ppt_url:
        playback_urls["ppt"] = str(ppt_url)

    # Phase 2: Check user_view_info
    if not playback_urls and video_id:
        view_info = fetch_user_view_info(ncut, video_id)
        for url_field in ("playUrl", "PlayUrl", "videoUrl", "VideoUrl",
                          "playbackUrl", "PlaybackUrl", "url", "Url"):
            val = get_field(view_info, url_field)
            if val:
                playback_urls["teacher"] = str(val)
                break

    # Phase 3: Multi-strategy stream URL discovery
    if not playback_urls:
        print("[DEBUG] No direct playback URLs found, running stream URL discovery...")
        stream_discovery = discover_video_stream_urls(
            ncut, video_id=video_id, new_id=video_guid or new_id,
            schedule_id=schedule_id, start_date=start_date,
        )
        print(f"[DEBUG] Stream discovery source: {stream_discovery['source']}")
        print(f"[DEBUG] Streams found: {len(stream_discovery.get('streams', []))}")
        if stream_discovery.get("urls"):
            playback_urls.update(stream_discovery["urls"])
        # Also record per-stream URLs
        for s in stream_discovery.get("streams", []):
            kind = s.get("kind", "stream")
            if kind not in playback_urls:
                playback_urls[kind] = s["url"]

    # Fetch transcript
    transcript_segments: list[dict[str, Any]] = []
    transcript_text = ""
    if video_guid:
        transcript_segments, transcript_text = fetch_transcript(ncut, video_guid)
    # Try with videoID as fallback
    if not transcript_segments and video_id and video_id != video_guid:
        transcript_segments, transcript_text = fetch_transcript(ncut, video_id)

    # Normalize transcript
    transcript_segments, transcript_text = flatten_transcript(transcript_segments)

    # Build metadata
    start_at_ts = 0
    if start_at:
        try:
            start_at_ts = int(float(str(start_at)))
        except (ValueError, TypeError):
            start_at_ts = 0

    metadata: dict[str, Any] = {
        "source_url": args.url,
        "source_platform": "ncut.smartclass.cn",
        "video_id": video_id,
        "new_id": video_guid,
        "course_id": course_id,
        "course_title": course_title or "",
        "sub_title": video_title or "",
        "lecturer_name": lecturer or "",
        "user_name": user_name or "",
        "duration": duration if duration else 0,
        "schedule_id": schedule_id,
        "start_date": start_date,
        "start_at": start_at_ts,
        "has_transcript": bool(transcript_segments),
        "transcript_segment_count": len(transcript_segments),
        "playback_urls": playback_urls,
        "stream_discovery": stream_discovery,
        "preferred_stream": args.preferred_stream,
    }

    # Compute transcript coverage and diagnosis
    metadata["transcript_coverage"] = transcript_coverage_info(metadata, transcript_segments)
    metadata["replay_diagnosis"] = build_replay_diagnosis(metadata, transcript_segments)

    # Write artifacts
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # Preserve existing cloud ASR transcript if platform transcript is empty
    if not transcript_segments:
        t_json = output_dir / "transcript.json"
        t_txt = output_dir / "transcript.txt"
        if t_json.exists() and t_txt.exists():
            try:
                existing = json.loads(t_json.read_text(encoding="utf-8"))
                if isinstance(existing, list) and len(existing) > 0:
                    print(f"[NOTE] Preserving existing cloud ASR transcript ({len(existing)} segments).")
                    transcript_segments = existing
                    transcript_text = t_txt.read_text(encoding="utf-8")
                    metadata["has_transcript"] = True
                    metadata["transcript_segment_count"] = len(transcript_segments)
                    metadata["transcript_source"] = "cloud-asr"
            except Exception as e:
                print(f"[WARN] Could not load existing transcript: {e}")
    (output_dir / "transcript.json").write_text(
        json.dumps(transcript_segments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_text(output_dir / "transcript.txt", transcript_text)

    # Optional: PPT outline
    if args.extract_ppt_outline and playback_urls.get("ppt"):
        outline_result = extract_ppt_outline(output_dir, playback_urls["ppt"])
        metadata["ppt_outline_status"] = outline_result.get("status", "failed")
        metadata["ppt_outline_dir"] = outline_result.get("outline_dir", "")

    # Optional: Download video
    if args.download_video:
        download_url = playback_urls.get("teacher") or (
            playback_urls.get("ppt") if args.preferred_stream == "ppt" else ""
        )
        if not download_url and stream_discovery.get("streams"):
            download_url = stream_discovery["streams"][0]["url"]
        if download_url:
            video_ext = ".mp4"
            if ".m3u8" in download_url:
                video_ext = ".m3u8"
            elif ".flv" in download_url:
                video_ext = ".flv"
            video_path = output_dir / f"video{video_ext}"
            print(f"[DEBUG] Downloading video from: {download_url[:100]}...")
            dl_result = download_video(download_url, video_path)
            metadata["video_download"] = dl_result
            print(f"[DEBUG] Video download: {dl_result.get('status')}")
        else:
            metadata["video_download"] = {
                "status": "skipped", "error": "No playable video URL discovered"
            }

    # Optional: Markdown note
    if args.export_markdown_note:
        note_path = Path(args.markdown_note_file) if args.markdown_note_file else \
                    output_dir / "lesson_note.md"
        try:
            note_result = export_markdown_note(
                output_dir, metadata, transcript_segments, transcript_text,
                note_path, args.markdown_note_mode,
            )
        except Exception as exc:
            note_result = {
                "status": "failed",
                "note_path": str(note_path),
                "error": str(exc),
            }
        metadata["markdown_note_status"] = note_result.get("status", "failed")
        metadata["markdown_note_path"] = note_result.get("note_path", str(note_path))
        metadata["markdown_note_result"] = note_result

    # Cloud ASR hint when platform transcript is insufficient
    diagnosis_status = metadata.get("replay_diagnosis", {}).get("status", "")
    if diagnosis_status in ("waiting_transcript", "partial_transcript"):
        print(
            f"\n[NOTE] Platform transcript is {diagnosis_status}.\n"
            f"  Consider running cloud ASR:\n"
            f"  python transcribe_ncut_video.py \"{output_dir / 'metadata.json'}\" --output-dir \"{output_dir}\"\n",
            file=sys.stderr,
        )

    # Final output
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
