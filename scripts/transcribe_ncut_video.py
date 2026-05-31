#!/usr/bin/env python3
"""
Cloud ASR transcription for NCUT videos without built-in captions.

Uses Baidu AI Cloud long-audio ASR API (free tier: ~5 hours/day).
No 3GB model download, no local GPU needed — audio extracted from stream,
uploaded to cloud, transcript returned in ~2-5 minutes for a 2-hour video.

Supports:
  - Baidu Cloud ASR (default, simplest free tier)
  - Extensible to Alibaba Cloud / iFlytek / Azure

Usage:
  python transcribe_ncut_video.py "videoID=xxxxxxxx" --output-dir test_out
  python transcribe_ncut_video.py metadata.json --provider baidu
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests

# Load .env if available (python-dotenv optional)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# --------------- Config ---------------

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent

# Import the main extractor for session/auth reuse
sys.path.insert(0, str(SCRIPT_DIR))
from extract_ncut_classroom import (
    NcutSession,
    build_session,
    discover_video_stream_urls,
    fetch_video_detail,
    fetch_video_list,
    get_current_user,
    parse_ncut_url,
    sanitize_filename,
    write_text,
    format_seconds,
)

# --------------- Baidu ASR ---------------

BAIDU_OAUTH_URL = "https://aip.baidubce.com/oauth/2.0/token"
BAIDU_ASR_CREATE_URL = "https://aip.baidubce.com/rpc/2.0/aasr/v1/create"
BAIDU_ASR_QUERY_URL = "https://aip.baidubce.com/rpc/2.0/aasr/v1/query"


class BaiduASRBackend:
    """Baidu Cloud long-audio ASR backend.

    Setup:
      1. Go to https://console.bce.baidu.com/ai/#/ai/speech/overview
      2. Create an application → get API Key + Secret Key
      3. Set BAIDU_ASR_API_KEY and BAIDU_ASR_SECRET_KEY env vars
    """

    def __init__(self, api_key: str = "", secret_key: str = ""):
        self.api_key = api_key or os.environ.get("BAIDU_ASR_API_KEY", "")
        self.secret_key = secret_key or os.environ.get("BAIDU_ASR_SECRET_KEY", "")
        if not self.api_key or not self.secret_key:
            raise SystemExit(
                "Baidu ASR requires API credentials.\n"
                "Set BAIDU_ASR_API_KEY and BAIDU_ASR_SECRET_KEY environment variables.\n"
                "Get them at: https://console.bce.baidu.com/ai/#/ai/speech/overview"
            )
        self._token: str = ""
        self._token_expiry: float = 0

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expiry:
            return self._token
        resp = requests.post(
            BAIDU_OAUTH_URL,
            params={
                "grant_type": "client_credentials",
                "client_id": self.api_key,
                "client_secret": self.secret_key,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = data["access_token"]
        self._token_expiry = time.time() + data.get("expires_in", 86400) - 300
        return self._token

    def transcribe(self, audio_path: str, callback_url: str = "") -> dict[str, Any]:
        """Submit a long audio file for transcription. Blocks until complete."""
        token = self._get_token()

        # Step 1: Submit task
        payload: dict[str, Any] = {
            "format": "m4a",
            "rate": 16000,
            "lang": "zh",
        }
        if callback_url:
            payload["callback"] = callback_url

        with open(audio_path, "rb") as f:
            files = {"audio": (os.path.basename(audio_path), f, "audio/mp4")}
            resp = requests.post(
                f"{BAIDU_ASR_CREATE_URL}?access_token={token}",
                params=payload,
                files=files,
                timeout=120,
            )

        resp.raise_for_status()
        result = resp.json()
        if result.get("err_no") != 0:
            raise RuntimeError(f"Baidu ASR submit failed: {result}")

        task_id = result.get("task_id", "")
        if not task_id:
            raise RuntimeError(f"No task_id in response: {result}")

        print(f"[ASR] Task submitted: {task_id} | estimated ~2-5 minutes")

        # Step 2: Poll for completion
        max_wait = 600  # 10 minutes max
        poll_interval = 10
        waited = 0
        while waited < max_wait:
            time.sleep(poll_interval)
            waited += poll_interval
            resp = requests.post(
                f"{BAIDU_ASR_QUERY_URL}?access_token={token}",
                json={"task_ids": [task_id]},
                timeout=30,
            )
            resp.raise_for_status()
            query_result = resp.json()
            if query_result.get("err_no") != 0:
                print(f"[ASR] Query error: {query_result}")
                continue
            tasks_info = query_result.get("tasks_info", [])
            if tasks_info:
                task = tasks_info[0]
                status = task.get("task_status", "")
                if status == "Success":
                    print(f"[ASR] Transcription complete!")
                    return task.get("task_result", {})
                elif status == "Failed":
                    raise RuntimeError(f"Baidu ASR task failed: {task}")
                print(f"[ASR] Status: {status} ({waited}s elapsed)")
        raise TimeoutError(f"ASR task {task_id} timed out after {max_wait}s")

    def result_to_transcript(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Convert Baidu ASR result to standard transcript format."""
        segments: list[dict[str, Any]] = []
        detailed = result.get("detailed_result", [])
        for item in detailed:
            text = item.get("res", "")
            begin_ms = item.get(" bg", item.get("begin", 0))
            end_ms = item.get("ed", item.get("end", 0))
            segments.append({
                "begin_sec": float(begin_ms) / 1000.0 if begin_ms else 0,
                "end_sec": float(end_ms) / 1000.0 if end_ms else 0,
                "text": str(text),
            })
        return segments


# --------------- Aliyun ASR ---------------

ALIYUN_META_ENDPOINT = "https://nls-meta.cn-shanghai.aliyuncs.com/"
ALIYUN_GATEWAY_URL = "https://nls-gateway.cn-shanghai.aliyuncs.com/stream/v1/asr"
ALIYUN_TOKEN_VERSION = "2019-02-28"
ALIYUN_FILETRANS_ENDPOINT = "https://filetrans.cn-shanghai.aliyuncs.com/"
ALIYUN_FILETRANS_VERSION = "2019-08-23"


class AliyunASRBackend:
    """Aliyun (Alibaba Cloud) recording file recognition backend.

    Uses CreateToken POP API for auth, then submits binary audio to
    nls-gateway for real-time streaming recognition.

    Setup:
      1. Activate Intelligent Speech Interaction service
      2. Create a project at https://nls-portal.console.aliyun.com/
      3. Get AppKey from the project
      4. Create RAM user with AliyunNLSFullAccess policy, get AccessKey
      5. Set env vars: ALIYUN_ACCESS_KEY_ID, ALIYUN_ACCESS_KEY_SECRET, ALIYUN_NLS_APP_KEY
    """

    def __init__(self, access_key_id: str = "", access_key_secret: str = "",
                 app_key: str = "", oss_bucket: str = "", oss_endpoint: str = ""):
        self.ak_id = access_key_id or os.environ.get("ALIYUN_ACCESS_KEY_ID", "")
        self.ak_secret = access_key_secret or os.environ.get("ALIYUN_ACCESS_KEY_SECRET", "")
        self.app_key = app_key or os.environ.get("ALIYUN_NLS_APP_KEY", "")
        self.oss_bucket = oss_bucket or os.environ.get("ALIYUN_OSS_BUCKET", "")
        self.oss_endpoint = oss_endpoint or os.environ.get(
            "ALIYUN_OSS_ENDPOINT", "oss-cn-shanghai.aliyuncs.com"
        )
        if not self.ak_id or not self.ak_secret or not self.app_key:
            raise SystemExit(
                "Aliyun ASR requires ALIYUN_ACCESS_KEY_ID, ALIYUN_ACCESS_KEY_SECRET, "
                "and ALIYUN_NLS_APP_KEY environment variables.\n"
                "Get them at: https://nls-portal.console.aliyun.com/"
            )
        self._token: str = ""
        self._token_expiry: float = 0

    @staticmethod
    def _percent_encode(s: str) -> str:
        import urllib.parse
        return urllib.parse.quote(str(s), safe="")

    def _pop_sign(self, method: str, params: dict[str, str]) -> str:
        """Generate POP HMAC-SHA1 signature for Aliyun POP API."""
        import base64
        import hashlib
        import hmac

        sorted_keys = sorted(params.keys())
        canonicalized = "&".join(
            f"{self._percent_encode(k)}={self._percent_encode(params[k])}"
            for k in sorted_keys
        )
        string_to_sign = (
            f"{method}&{self._percent_encode('/')}&"
            f"{self._percent_encode(canonicalized)}"
        )
        key = (self.ak_secret + "&").encode("utf-8")
        sig = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha1).digest()
        return base64.b64encode(sig).decode("utf-8")

    def _create_token(self) -> str:
        """Obtain NLS token via CreateToken POP API."""
        import random

        if self._token and time.time() + 300 < self._token_expiry:
            return self._token

        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        params: dict[str, str] = {
            "AccessKeyId": self.ak_id,
            "Action": "CreateToken",
            "Format": "JSON",
            "RegionId": "cn-shanghai",
            "SignatureMethod": "HMAC-SHA1",
            "SignatureNonce": str(int(time.time() * 1000))
            + str(random.randint(1000, 9999)),
            "SignatureVersion": "1.0",
            "Timestamp": timestamp,
            "Version": ALIYUN_TOKEN_VERSION,
        }
        params["Signature"] = self._pop_sign("GET", params)

        resp = requests.get(ALIYUN_META_ENDPOINT, params=params, timeout=15)
        if resp.status_code != 200:
            raise RuntimeError(f"CreateToken HTTP {resp.status_code}: {resp.text[:500]}")

        data = resp.json()
        token_info = data.get("Token", {})
        self._token = token_info.get("Id", "")
        self._token_expiry = float(token_info.get("ExpireTime", 0))
        if not self._token:
            raise RuntimeError(f"CreateToken returned no token: {data}")
        return self._token

    def transcribe(self, audio_path: str, file_link: str = "") -> dict[str, Any]:
        """Transcribe audio via nls-gateway HTTP POST (up to ~2 min).
        For longer files, use transcribe_websocket().
        """
        token = self._create_token()

        # Convert to PCM 16kHz mono if needed
        pcm_data = self._prepare_pcm(audio_path)
        file_size = len(pcm_data)
        duration = file_size / 32000  # 16kHz * 2 bytes/sample = 32000 bytes/sec
        print(f"[ALIYUN] Submitting {file_size / (1024 * 1024):.1f} MB PCM ({duration:.0f}s)...")

        if duration > 120:
            print("[ALIYUN] Audio > 2 minutes, switching to WebSocket mode...")
            return self._transcribe_websocket(pcm_data, token)

        resp = requests.post(
            ALIYUN_GATEWAY_URL,
            params={
                "appkey": self.app_key,
                "token": token,
                "format": "pcm",
                "sample_rate": "16000",
                "enable_punctuation_prediction": "true",
                "enable_inverse_text_normalization": "true",
            },
            headers={"Content-Type": "application/octet-stream"},
            data=pcm_data,
            timeout=300,
        )

        if resp.status_code != 200:
            raise RuntimeError(
                f"Aliyun ASR HTTP {resp.status_code}: {resp.text[:500]}"
            )

        result = resp.json()
        if result.get("status") != 20000000:
            raise RuntimeError(
                f"Aliyun ASR failed: {json.dumps(result, ensure_ascii=False)}"
            )

        print(f"[ALIYUN] Transcription complete!")
        return result

    def _transcribe_websocket(self, pcm_data: bytes, token: str) -> dict[str, Any]:
        """Transcribe via nls-gateway WebSocket for long audio (up to 2h)."""
        import threading
        import uuid

        try:
            import websocket
        except ImportError:
            raise SystemExit(
                "websocket-client is required for long audio transcription.\n"
                "Install: pip install websocket-client"
            )

        result_holder: dict[str, Any] = {"result": "", "sentences": []}
        ws_done = threading.Event()

        ws_url = (
            f"wss://nls-gateway.cn-shanghai.aliyuncs.com/ws/v1?"
            f"appkey={self.app_key}&token={token}"
        )

        task_id = uuid.uuid4().hex
        started = threading.Event()

        def make_header(name: str) -> dict:
            return {
                "message_id": uuid.uuid4().hex,
                "task_id": task_id,
                "namespace": "SpeechTranscriber",
                "name": name,
                "appkey": self.app_key,
            }

        def on_message(ws, message):
            msg = json.loads(message)
            header_name = msg.get("header", {}).get("name", "")
            print(f"[ALIYUN WS] Received: {header_name}")
            if header_name == "SentenceEnd":
                payload = msg.get("payload", {})
                result_holder["sentences"].append({
                    "text": payload.get("result", ""),
                    "begin_time": payload.get("begin_time", 0),
                    "end_time": payload.get("end_time", 0),
                })
                result_holder["result"] += payload.get("result", "")
            elif header_name == "TranscriptionStarted":
                started.set()
            elif header_name == "TranscriptionCompleted":
                ws_done.set()
            elif header_name == "TranscriptionResultChanged":
                pass  # intermediate result, ignored

        def on_error(ws, error):
            print(f"[ALIYUN WS] Error: {error}")

        def on_close(ws, close_status_code, close_msg):
            print(f"[ALIYUN WS] Close: code={close_status_code}, msg={close_msg}")
            ws_done.set()

        def on_open(ws):
            print(f"[ALIYUN WS] Connected, sending StartTranscription...")
            start_cmd = json.dumps({
                "header": make_header("StartTranscription"),
                "payload": {
                    "format": "pcm",
                    "sample_rate": 16000,
                    "enable_intermediate_result": False,
                    "enable_punctuation_prediction": True,
                    "enable_inverse_text_normalization": True,
                    "max_sentence_silence": 800,
                },
            })
            ws.send(start_cmd)
            # Send audio in a separate thread so we don't block the WS event loop
            def send_audio():
                if not started.wait(timeout=30):
                    print("[ALIYUN WS] Timeout waiting for TranscriptionStarted")
                    ws_done.set()
                    return
                chunk_size = 32000
                offset = 0
                while offset < len(pcm_data) and not ws_done.is_set():
                    chunk = pcm_data[offset : offset + chunk_size]
                    ws.send(chunk, opcode=0x2)
                    offset += chunk_size
                    time.sleep(0.02)
                stop_cmd = json.dumps({
                    "header": make_header("StopTranscription"),
                })
                ws.send(stop_cmd)
            threading.Thread(target=send_audio, daemon=True).start()

        print(f"[ALIYUN WS] Connecting to nls-gateway WebSocket...")
        ws = websocket.WebSocketApp(
            ws_url,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
            on_open=on_open,
        )

        thread = threading.Thread(target=ws.run_forever, daemon=True)
        thread.start()

        # Wait for completion (timeout = audio duration + 60s)
        timeout = max(120, len(pcm_data) / 32000 + 60)
        if not ws_done.wait(timeout=timeout):
            ws.close()
            raise TimeoutError(f"WebSocket transcription timed out after {timeout:.0f}s")

        print(f"[ALIYUN WS] Transcription complete! {len(result_holder['sentences'])} sentences")
        return result_holder

    @staticmethod
    def _prepare_pcm(audio_path: str) -> bytes:
        """Convert input audio to 16kHz mono PCM if not already."""
        import tempfile
        ext = os.path.splitext(audio_path)[1].lower()
        if ext == ".pcm":
            with open(audio_path, "rb") as f:
                return f.read()
        # Convert via ffmpeg
        with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", audio_path,
                    "-vn", "-f", "s16le", "-ar", "16000", "-ac", "1",
                    tmp_path,
                ],
                check=True, capture_output=True, text=True, timeout=600,
            )
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def result_to_transcript(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Convert Aliyun ASR result to standard transcript format."""
        segments: list[dict[str, Any]] = []

        # Handle WebSocket result (sentences list with timestamps)
        sentences = result.get("sentences", [])
        if sentences:
            for item in sentences:
                if not isinstance(item, dict):
                    continue
                text = item.get("text", item.get("Text", ""))
                begin_ms = item.get("begin_time", item.get("BeginTime", 0))
                end_ms = item.get("end_time", item.get("EndTime", 0))
                segments.append({
                    "begin_sec": float(begin_ms) / 1000.0 if begin_ms else 0,
                    "end_sec": float(end_ms) / 1000.0 if end_ms else 0,
                    "text": str(text),
                })
            return segments

        # Handle HTTP REST result (flat text string, no per-sentence timestamps)
        raw_text = result.get("result", "")
        if not raw_text:
            return segments

        # Split into sentences on Chinese/English punctuation
        sentences_raw = re.split(r"(?<=[。！？.!?，,；;：:、\n])", str(raw_text))
        sentences_raw = [s.strip() for s in sentences_raw if s.strip()]

        if not sentences_raw:
            # No punctuation found — return as single segment
            segments.append({
                "begin_sec": 0,
                "end_sec": 0,
                "text": str(raw_text).strip(),
            })
            return segments

        for text in sentences_raw:
            segments.append({
                "begin_sec": 0,
                "end_sec": 0,
                "text": text,
            })
        return segments


# --------------- Audio Extraction ---------------

def _download_speed(downloaded_mb: float, elapsed: float, start_time: float) -> float:
    """Calculate download speed (MB/s), avoiding division by zero."""
    t = elapsed if elapsed > 0 else time.time() - start_time
    return downloaded_mb / t if t > 0 else 0


def download_video_parallel(url: str, output_path: Path, num_connections: int = 8) -> bool:
    """Download a video file using parallel HTTP Range requests.

    Splits the file into chunks, downloads them concurrently via ThreadPoolExecutor,
    then assembles into the final output file. Much faster than single-connection ffmpeg.

    Returns True on success, False if server doesn't support Range or download fails.
    """
    if output_path.exists() and output_path.stat().st_size > 1024:
        size_gb = output_path.stat().st_size / (1024 ** 3)
        print(f"[DOWNLOAD] Using cached video: {size_gb:.2f} GB")
        return True

    # Probe for file size and Range support
    try:
        resp = requests.head(url, timeout=30, headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/145.0.0.0 Safari/537.36"
            ),
            "Referer": "https://ncut.smartclass.cn/",
        })
        resp.raise_for_status()
        total_size = int(resp.headers.get("content-length", 0))
        if total_size == 0:
            print("[DOWNLOAD] Cannot determine file size")
            return False
        if resp.headers.get("accept-ranges", "").lower() != "bytes":
            print("[DOWNLOAD] Server does not support Range requests")
            return False
    except Exception as e:
        print(f"[DOWNLOAD] HEAD request failed: {e}")
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)

    chunk_size = (total_size + num_connections - 1) // num_connections
    downloaded = [0] * num_connections
    lock = threading.Lock()
    start_time = time.time()
    errors: list[str] = []

    def download_chunk(idx: int) -> str | None:
        start = idx * chunk_size
        end = min(start + chunk_size, total_size) - 1
        if start >= total_size:
            with lock:
                downloaded[idx] = 0
            return None

        part_path = output_path.with_suffix(f".part{idx:03d}")
        expected = end - start + 1

        for retry in range(3):
            try:
                resp = requests.get(url, headers={
                    "Range": f"bytes={start}-{end}",
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/145.0.0.0 Safari/537.36"
                    ),
                    "Referer": "https://ncut.smartclass.cn/",
                }, timeout=300, stream=True)
                resp.raise_for_status()

                chunk_downloaded = 0
                with open(part_path, "wb") as f:
                    for data in resp.iter_content(chunk_size=65536):
                        if data:
                            f.write(data)
                            chunk_downloaded += len(data)
                            with lock:
                                downloaded[idx] = chunk_downloaded

                if chunk_downloaded < expected * 0.99 and retry < 2:
                    time.sleep(1)
                    continue

                with lock:
                    downloaded[idx] = chunk_downloaded
                    total_mb = sum(downloaded) / (1024 ** 2)
                    elapsed = time.time() - start_time
                    speed = _download_speed(total_mb, elapsed, start_time)
                    pct = sum(downloaded) / total_size * 100
                    print(
                        f"\r[DOWNLOAD] {pct:.0f}% "
                        f"({total_mb:.0f}/{total_size / (1024 ** 2):.0f} MB) "
                        f"| {speed:.1f} MB/s | {elapsed:.0f}s",
                        end="",
                    )
                return str(part_path)

            except Exception as e:
                if retry == 2:
                    with lock:
                        errors.append(f"Chunk {idx}: {e}")
                else:
                    time.sleep(2)
        return None

    print(
        f"[DOWNLOAD] Parallel download "
        f"({num_connections} connections, {total_size / (1024 ** 2):.0f} MB)..."
    )

    part_files: list[str] = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=num_connections) as executor:
            futures = {executor.submit(download_chunk, i): i for i in range(num_connections)}
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                if result:
                    part_files.append(result)

        if errors:
            print(f"\n[DOWNLOAD] {len(errors)} chunk(s) failed: {errors[:3]}")
            return False

        print(f"\n[DOWNLOAD] Assembling {len(part_files)} chunks...")
        part_files.sort(key=lambda p: int(Path(p).suffix.lstrip(".part")))
        with open(output_path, "wb") as outf:
            for pf in part_files:
                with open(pf, "rb") as inf:
                    while True:
                        buf = inf.read(65536)
                        if not buf:
                            break
                        outf.write(buf)
                try:
                    Path(pf).unlink()
                except OSError:
                    pass

        final_size = output_path.stat().st_size
        elapsed = time.time() - start_time
        print(
            f"[DOWNLOAD] Complete: {final_size / (1024 ** 3):.2f} GB "
            f"in {elapsed:.0f}s ({_download_speed(final_size / (1024 ** 2), elapsed, 0):.1f} MB/s)"
        )
        return True

    except Exception as e:
        print(f"\n[DOWNLOAD] Failed: {e}")
        for pf in part_files:
            try:
                Path(pf).unlink(missing_ok=True)
            except OSError:
                pass
        return False


def extract_audio_from_video(video_url: str, output_path: Path, duration_limit: int = 0) -> bool:
    """Extract audio track from a video URL using ffmpeg.

    For remote HTTP URLs with Range support: downloads video in parallel chunks,
    then extracts audio locally (much faster than single-connection ffmpeg).
    Falls back to direct ffmpeg streaming if parallel download is not supported.

    Output format: m4a (AAC in MP4 container), 16kHz mono.
    Skips extraction if output file already exists and is valid.
    """
    if output_path.exists() and output_path.stat().st_size > 1024:
        size_mb = output_path.stat().st_size / (1024 * 1024)
        print(f"[AUDIO] Using existing audio file: {size_mb:.1f} MB")
        return True

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Clean up stale temp files
    for stale in [
        output_path,
        output_path.with_name(f"{output_path.stem}.part{output_path.suffix}"),
    ]:
        if stale.exists():
            try:
                stale.unlink()
            except OSError:
                pass

    temp_output = output_path.with_name(f"{output_path.stem}.part{output_path.suffix}")

    # --- Strategy 1: parallel download + local ffmpeg (for HTTP URLs) ---
    if video_url.startswith("http"):
        video_file = output_path.with_name(f"_{output_path.stem}_video.mp4")
        try:
            if download_video_parallel(video_url, video_file):
                print("[AUDIO] Extracting audio from local video...")
                extract_cmd = [
                    "ffmpeg", "-y", "-nostdin", "-threads", "0",
                    "-i", str(video_file),
                    "-vn", "-map", "0:a:0",
                    "-acodec", "aac", "-ar", "16000", "-ac", "1",
                    "-movflags", "+faststart",
                ]
                if duration_limit > 0:
                    extract_cmd += ["-t", str(duration_limit)]
                extract_cmd.append(str(temp_output))

                subprocess.run(
                    extract_cmd, check=True, capture_output=True, text=True, timeout=600,
                )
                try:
                    video_file.unlink()
                except OSError:
                    pass

                if temp_output.exists() and temp_output.stat().st_size > 1024:
                    temp_output.replace(output_path)
                    size_mb = output_path.stat().st_size / (1024 * 1024)
                    print(f"[AUDIO] Audio extracted: {size_mb:.1f} MB")
                    return True
        except subprocess.CalledProcessError as e:
            print(f"[AUDIO] Local ffmpeg error: {e.stderr[:500] if e.stderr else e}")
        except Exception as e:
            print(f"[AUDIO] Parallel download approach failed: {e}")
        finally:
            # Clean up partial downloads
            for f in Path(output_path.parent).glob(f"_*.part*"):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
            if video_file.exists():
                try:
                    video_file.unlink()
                except OSError:
                    pass

        print("[AUDIO] Falling back to direct ffmpeg streaming...")

    # --- Strategy 2: direct ffmpeg streaming (fallback) ---
    base_cmd = [
        "ffmpeg", "-y", "-nostdin", "-threads", "0",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "10",
        "-i", video_url,
        "-vn",
        "-map", "0:a:0",
    ]
    if duration_limit > 0:
        base_cmd += ["-t", str(duration_limit)]

    # Skip stream-copy for remote URLs (mp4 -> m4a stream-copy almost always fails)
    if video_url.startswith("http"):
        attempts = [
            (
                "transcode-aac",
                base_cmd + ["-acodec", "aac", "-ar", "16000", "-ac", "1", "-movflags", "+faststart", str(temp_output)],
            ),
        ]
    else:
        attempts = [
            (
                "stream-copy",
                base_cmd + ["-c:a", "copy", str(temp_output)],
            ),
            (
                "transcode-aac",
                base_cmd + ["-acodec", "aac", "-ar", "16000", "-ac", "1", "-movflags", "+faststart", str(temp_output)],
            ),
        ]

    print("[AUDIO] Extracting audio from stream...")
    for label, cmd in attempts:
        if temp_output.exists():
            try:
                temp_output.unlink()
            except OSError:
                pass

        print(f"[AUDIO] Attempt: {label}")
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=1800)
            if temp_output.exists() and temp_output.stat().st_size > 1024:
                temp_output.replace(output_path)
                size_mb = output_path.stat().st_size / (1024 * 1024)
                print(f"[AUDIO] Audio extracted: {size_mb:.1f} MB")
                return True
            print(f"[AUDIO] Attempt {label} produced a file that is too small.")
        except subprocess.CalledProcessError as e:
            print(f"[AUDIO] ffmpeg error ({label}): {e.stderr[:500] if e.stderr else e}")
        except subprocess.TimeoutExpired:
            print(f"[AUDIO] ffmpeg timed out ({label}).")

    if temp_output.exists():
        try:
            temp_output.unlink()
        except OSError:
            pass
    print("[AUDIO] Audio file too small or missing.")
    return False


# --------------- Video URL Discovery ---------------

def discover_video_url(
    session: NcutSession | None = None,
    video_id: str = "",
    new_id: str = "",
    schedule_id: str = "",
    start_date: str = "",
    metadata: dict[str, Any] | None = None,
) -> str:
    """Discover a playable video stream URL using multiple strategies.

    Priority:
    1. Existing playback_urls in metadata.json
    2. API-based multi-strategy discovery (discover_video_stream_urls)
    3. Hardcoded CDN URL patterns (last-resort fallback)
    """
    # Strategy 1: Check metadata for already-discovered URLs
    if metadata:
        playback_urls = metadata.get("playback_urls", {})
        if isinstance(playback_urls, dict):
            url = playback_urls.get("teacher") or playback_urls.get("ppt") or ""
            if url:
                print(f"[URL] Using playback URL from metadata.")
                return url
        stream_disc = metadata.get("stream_discovery", {})
        if isinstance(stream_disc, dict):
            streams = stream_disc.get("streams", [])
            if streams and isinstance(streams, list) and len(streams) > 0:
                url = streams[0].get("url", "")
                if url:
                    print(f"[URL] Using stream URL from metadata discovery trace.")
                    return url

    # Strategy 2: API-based multi-strategy discovery (requires session)
    if session is None:
        raise SystemExit(
            "Cannot discover video stream URL (no session and no playback_urls in metadata).\n"
            "Run with --browser-runtime-auth to authenticate."
        )
    print("[URL] Running multi-strategy stream URL discovery...")
    discovery = discover_video_stream_urls(
        session, video_id=video_id, new_id=new_id,
        schedule_id=schedule_id, start_date=start_date,
    )
    print(f"[URL] Discovery source: {discovery.get('source', 'none')}")
    streams = discovery.get("streams", [])
    if streams:
        url = streams[0].get("url", "")
        if url:
            print(f"[URL] Found via {discovery['source']}: {url[:100]}...")
            return url
    urls = discovery.get("urls", {})
    if urls:
        url = urls.get("teacher") or urls.get("ppt") or next(iter(urls.values()), "")
        if url:
            print(f"[URL] Found via {discovery['source']}")
            return url

    # Strategy 3: CDN Index.json + fallback patterns (last resort)
    if schedule_id and start_date:
        date_path = start_date.replace("-", "/")
        base_cdn = f"https://lubo.ncut.edu.cn:8083/bfvod1/{date_path}/{schedule_id}/1"
        # 3a: Try Index.json to discover exact mp4 filenames
        try:
            index_url = f"{base_cdn}/Index.json"
            resp = session.session.get(index_url, timeout=15)
            if resp.status_code == 200 and resp.text:
                m = re.search(r'var\s+Info\s*=\s*(\{.*\})\s*;?\s*$', resp.text, re.DOTALL)
                if m:
                    info = json.loads(m.group(1))
                    for key in ("Video1", "VGA"):
                        entry = info.get(key, {})
                        src = entry.get("Src", "")
                        if src and src.endswith(".mp4"):
                            url = f"{base_cdn}/{src}"
                            print(f"[URL] Found via Index.json {key}: {url}")
                            return url
        except Exception:
            pass
        # 3b: Fallback to known mp4 filenames
        fallbacks = [
            f"{base_cdn}/Video1.mp4",
            f"{base_cdn}/VGA.mp4",
            f"https://ncutvod.smartclass.cn:8083/bfvod/{date_path}/{schedule_id}/1/Video1.mp4",
        ]
        for url in fallbacks:
            try:
                resp = session.session.head(url, timeout=10)
                if resp.status_code == 200:
                    print(f"[URL] Found stream via CDN fallback: {url}")
                    return url
            except Exception:
                pass
        print(f"[URL] Using default CDN URL (unverified).")
        return fallbacks[0]

    raise SystemExit(
        "Cannot discover video stream URL.\n"
        "Options:\n"
        "  1. Run extract_ncut_classroom.py first to cache playback URLs in metadata.json\n"
        "  2. Provide a metadata.json with playback_urls already populated\n"
        "  3. Ensure the video has schedule_id and start_date for CDN URL construction"
    )


# --------------- Main Pipeline ---------------

def main():
    parser = argparse.ArgumentParser(
        description="Cloud ASR transcription for NCUT videos"
    )
    parser.add_argument(
        "source",
        help="NCUT video URL, 'videoID=xxx', or path to metadata.json",
    )
    parser.add_argument("--output-dir", default="transcript_out", help="Output directory")
    parser.add_argument(
        "--provider", default="aliyun", choices=["baidu", "aliyun"],
        help="ASR provider (default: aliyun)"
    )
    parser.add_argument(
        "--browser-runtime-auth", action="store_true",
        help="Authenticate via browser (needed if session expired)"
    )
    parser.add_argument(
        "--keep-audio", action="store_true",
        help="Keep extracted audio file (deleted by default after ASR)"
    )
    parser.add_argument(
        "--audio-duration-limit", type=int, default=0,
        help="Limit audio extraction to N seconds (for testing)"
    )
    parser.add_argument(
        "--file-link", default="",
        help="Pre-uploaded audio file URL (bypasses OSS upload for Aliyun)"
    )
    parser.add_argument(
        "--oss-bucket", default="",
        help="Aliyun OSS bucket name for auto-upload (env: ALIYUN_OSS_BUCKET)"
    )
    parser.add_argument(
        "--oss-endpoint", default="oss-cn-shanghai.aliyuncs.com",
        help="Aliyun OSS endpoint (default: oss-cn-shanghai.aliyuncs.com)"
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Load or discover video metadata ──
    source = args.source.strip()

    if source.endswith(".json") and Path(source).exists():
        meta = json.loads(Path(source).read_text(encoding="utf-8"))
        video_id = str(meta.get("video_id", ""))
        video_guid = str(meta.get("new_id", ""))
        schedule_id = str(meta.get("schedule_id", ""))
        start_date = str(meta.get("start_date", ""))
        if not start_date and meta.get("sub_title"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", str(meta["sub_title"]))
            if m:
                start_date = m.group(1)
        duration = meta.get("duration", 0)
        # Skip NCUT session if we already have playback URLs in metadata
        playback_urls = meta.get("playback_urls", {})
        if playback_urls and isinstance(playback_urls, dict) and (playback_urls.get("teacher") or playback_urls.get("ppt")):
            session = None
            print("[INFO] Using cached playback URLs from metadata, NCUT session not required.")
        else:
            session = build_session(allow_runtime_auth=args.browser_runtime_auth)
    else:
        # ── Build session once (reused for all API calls) ──
        session = build_session(allow_runtime_auth=args.browser_runtime_auth)
        # Parse from URL/videoID
        ids = parse_ncut_url(source)
        video_id = ids.get("video_id", source)
        video_guid = ids.get("new_id", "")

        user_info = get_current_user(session)
        if not user_info:
            raise SystemExit("Authentication failed.")

        # Fetch full video detail from the list
        video_detail = {}
        if video_guid:
            video_detail = fetch_video_detail(session, video_guid)
        if not video_detail:
            items = fetch_video_list(session, "", page=1, page_size=200)
            for item in items:
                if str(item.get("VideoID", "")) == video_id:
                    video_detail = item
                    break

        if not video_detail:
            raise SystemExit(f"Could not find video {video_id}")

        schedule_id = str(video_detail.get("ScheduleID", ""))
        start_date = str(video_detail.get("StartTime", ""))[:10]  # YYYY-MM-DD
        duration = video_detail.get("Duration", 0)
        course_title = video_detail.get("CourseName", "")
        lecturer = video_detail.get("Teachers", "")
        video_guid = video_detail.get("NewID", video_guid)

        # Save metadata
        meta = {
            "video_id": video_id,
            "new_id": video_guid,
            "schedule_id": schedule_id,
            "start_date": start_date,
            "duration": duration,
            "course_title": course_title,
            "lecturer_name": lecturer,
            "user_name": user_info.get("Name", ""),
        }
        (output_dir / "metadata.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print(f"[INFO] Video: {video_id} | Schedule: {schedule_id} | Duration: {format_seconds(duration)}")

    # ── Get video stream URL ──
    video_url = discover_video_url(
        session,
        video_id=video_id,
        new_id=video_guid,
        schedule_id=schedule_id,
        start_date=start_date,
        metadata=meta,
    )

    # ── Extract audio ──
    audio_path = output_dir / f"audio_{video_id}.m4a"
    if not extract_audio_from_video(video_url, audio_path, args.audio_duration_limit):
        raise SystemExit("Audio extraction failed. Check the video URL and ffmpeg installation.")

    # ── Run ASR ──
    if args.provider == "baidu":
        backend = BaiduASRBackend()
    elif args.provider == "aliyun":
        backend = AliyunASRBackend(
            oss_bucket=args.oss_bucket,
            oss_endpoint=args.oss_endpoint,
        )
    else:
        raise SystemExit(f"Unknown provider: {args.provider}")

    print(f"[ASR] Sending audio to {args.provider.upper()} for transcription...")
    if args.provider == "aliyun":
        asr_result = backend.transcribe(str(audio_path), file_link=args.file_link)
    else:
        asr_result = backend.transcribe(str(audio_path))
    segments = backend.result_to_transcript(asr_result)

    # ── Save transcript ──
    transcript_text = ""
    for seg in segments:
        ts = format_seconds(seg["begin_sec"])
        transcript_text += f"[{ts}] {seg['text']}\n"

    (output_dir / "transcript.json").write_text(
        json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_text(output_dir / "transcript.txt", transcript_text)
    print(f"[DONE] Transcript: {len(segments)} segments saved to {output_dir}")

    # ── Cleanup ──
    if not args.keep_audio and audio_path.exists():
        audio_path.unlink()
        print(f"[CLEANUP] Audio file deleted (use --keep-audio to preserve).")


if __name__ == "__main__":
    main()
