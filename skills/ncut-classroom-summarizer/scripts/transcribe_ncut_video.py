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
  python transcribe_ncut_video.py "videoID=37332504" --output-dir test_out
  python transcribe_ncut_video.py metadata.json --provider baidu
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests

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

ALIYUN_ASR_URL = "https://nls-slp.cn-shanghai.aliyuncs.com/"


class AliyunASRBackend:
    """Aliyun (Alibaba Cloud) recording file recognition backend.

    Setup:
      1. Activate Intelligent Speech Interaction service
      2. Create a project at https://nls-portal.console.aliyun.com/
      3. Get AppKey from the project
      4. Create RAM user with AliyunNLSFullAccess policy, get AccessKey
      5. Set env vars: ALIYUN_ACCESS_KEY_ID, ALIYUN_ACCESS_KEY_SECRET, ALIYUN_NLS_APP_KEY
    """

    def __init__(self, access_key_id: str = "", access_key_secret: str = "",
                 app_key: str = ""):
        self.ak_id = access_key_id or os.environ.get("ALIYUN_ACCESS_KEY_ID", "")
        self.ak_secret = access_key_secret or os.environ.get("ALIYUN_ACCESS_KEY_SECRET", "")
        self.app_key = app_key or os.environ.get("ALIYUN_NLS_APP_KEY", "")
        if not self.ak_id or not self.ak_secret or not self.app_key:
            raise SystemExit(
                "Aliyun ASR requires ALIYUN_ACCESS_KEY_ID, ALIYUN_ACCESS_KEY_SECRET, "
                "and ALIYUN_NLS_APP_KEY environment variables.\n"
                "Get them at: https://nls-portal.console.aliyun.com/"
            )

    def _generate_token(self) -> str:
        """Generate a NLS token using HMAC-SHA1 signing per Aliyun docs."""
        import base64
        import hashlib
        import hmac
        expiration = int(time.time()) + 3600
        # Step 1: build the payload to sign
        payload = json.dumps({
            "accessKeyId": self.ak_id,
            "expiration": expiration,
        }, sort_keys=True)
        # Step 2: HMAC-SHA1 sign with AccessKeySecret
        signature = hmac.new(
            self.ak_secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        signature_b64 = base64.b64encode(signature).decode("utf-8")
        # Step 3: assemble full token and base64-encode
        token_data = json.dumps({
            "accessKeyId": self.ak_id,
            "expiration": expiration,
            "signature": signature_b64,
        }, sort_keys=True)
        return base64.b64encode(token_data.encode("utf-8")).decode("utf-8")

    def transcribe(self, audio_path: str) -> dict[str, Any]:
        """Submit audio file via RESTful API, poll until complete."""
        token = self._generate_token()
        file_size = os.path.getsize(audio_path)

        # Parse format from extension
        ext = os.path.splitext(audio_path)[1].lower().lstrip(".")
        format_map = {"mp3": "mp3", "m4a": "m4a", "wav": "wav", "pcm": "pcm"}
        fmt = format_map.get(ext, "mp3")

        # Step 1: Submit task via HTTP POST with binary audio
        print(f"[ALIYUN] Submitting {file_size / (1024 * 1024):.1f} MB audio ({fmt})...")
        with open(audio_path, "rb") as f:
            audio_data = f.read()

        resp = requests.post(
            ALIYUN_ASR_URL,
            params={
                "appkey": self.app_key, "token": token,
                "Format": "JSON", "Version": "2018-08-19",
            },
            headers={
                "X-NLS-Token": token,
                "Content-Type": "application/octet-stream",
            },
            data=audio_data,
            timeout=120,
        )

        if resp.status_code != 200:
            raise RuntimeError(f"Aliyun submit failed HTTP {resp.status_code}: {resp.text[:500]}")

        result = resp.json()
        if result.get("status") != 200 or result.get("statusText") != "SUCCESS":
            raise RuntimeError(f"Aliyun submit failed: {json.dumps(result, ensure_ascii=False)}")

        task_id = result.get("id", "")
        if not task_id:
            raise RuntimeError(f"No task_id in response: {result}")

        print(f"[ALIYUN] Task submitted: {task_id} | waiting for completion...")

        # Step 2: Poll for result
        max_wait = 600
        poll_interval = 5
        waited = 0
        while waited < max_wait:
            time.sleep(poll_interval)
            waited += poll_interval

            resp = requests.get(
                f"{ALIYUN_ASR_URL}{task_id}",
                params={
                    "appkey": self.app_key, "token": token,
                    "Format": "JSON", "Version": "2018-08-19",
                },
                timeout=30,
            )
            if resp.status_code != 200:
                print(f"[ALIYUN] Query HTTP {resp.status_code}: {resp.text[:200]}")
                continue

            query_result = resp.json()
            status = query_result.get("status", "")
            if status == "SUCCEEDED":
                print(f"[ALIYUN] Transcription complete!")
                return query_result
            elif status == "FAILED":
                raise RuntimeError(f"Aliyun task failed: {query_result}")
            print(f"[ALIYUN] Status: {status} ({waited}s elapsed)")

        raise TimeoutError(f"Aliyun task {task_id} timed out after {max_wait}s")

    def result_to_transcript(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Convert Aliyun ASR result to standard transcript format."""
        segments: list[dict[str, Any]] = []
        sentences = result.get("result", {}).get("sentences", [])
        if not sentences:
            sentences = result.get("result", [])
        for item in sentences:
            if not isinstance(item, dict):
                continue
            text = item.get("text", "")
            begin_ms = item.get("begin_time", 0)
            end_ms = item.get("end_time", 0)
            segments.append({
                "begin_sec": float(begin_ms) / 1000.0 if begin_ms else 0,
                "end_sec": float(end_ms) / 1000.0 if end_ms else 0,
                "text": str(text),
            })
        return segments


# --------------- Audio Extraction ---------------

def extract_audio_from_video(video_url: str, output_path: Path, duration_limit: int = 0) -> bool:
    """Extract audio track from a video stream URL using ffmpeg.

    Downloads only the audio stream (not the full video), saving bandwidth and disk space.
    Output format: m4a (AAC in MP4 container), 16kHz mono — compatible with most ASR APIs.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y",
        "-i", video_url,
        "-vn",  # no video
        "-acodec", "aac",
        "-ar", "16000",
        "-ac", "1",
        "-movflags", "+faststart",
    ]
    if duration_limit > 0:
        cmd += ["-t", str(duration_limit)]
    cmd.append(str(output_path))

    print(f"[AUDIO] Extracting audio from stream...")
    print(f"[AUDIO] Command: {' '.join(cmd)}")
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=1800)
        if output_path.exists() and output_path.stat().st_size > 1024:
            size_mb = output_path.stat().st_size / (1024 * 1024)
            print(f"[AUDIO] Audio extracted: {size_mb:.1f} MB")
            return True
        print("[AUDIO] Audio file too small or missing.")
        return False
    except subprocess.CalledProcessError as e:
        print(f"[AUDIO] ffmpeg error: {e.stderr[:500] if e.stderr else e}")
        return False
    except subprocess.TimeoutExpired:
        print("[AUDIO] ffmpeg timed out.")
        return False


# --------------- Video URL Discovery ---------------

def discover_video_url(
    session: NcutSession,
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

    # Strategy 2: API-based multi-strategy discovery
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
        "--provider", default="baidu", choices=["baidu", "aliyun"],
        help="ASR provider (default: baidu)"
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
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Build session once (reused for all API calls) ──
    session = build_session(allow_runtime_auth=args.browser_runtime_auth)

    # ── Load or discover video metadata ──
    source = args.source.strip()

    if source.endswith(".json") and Path(source).exists():
        # Load from existing metadata.json
        meta = json.loads(Path(source).read_text(encoding="utf-8"))
        video_id = str(meta.get("video_id", ""))
        video_guid = str(meta.get("new_id", ""))
        schedule_id = str(meta.get("schedule_id", ""))
        start_date = str(meta.get("start_date", ""))
        # Infer start_date from sub_title if not present directly
        if not start_date and meta.get("sub_title"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", str(meta["sub_title"]))
            if m:
                start_date = m.group(1)
        duration = meta.get("duration", 0)
    else:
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
        backend = AliyunASRBackend()
    else:
        raise SystemExit(f"Unknown provider: {args.provider}")

    print(f"[ASR] Sending audio to {args.provider.upper()} for transcription...")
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
