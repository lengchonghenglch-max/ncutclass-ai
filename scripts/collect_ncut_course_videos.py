#!/usr/bin/env python3
"""
Enumerate and batch-extract NCUT smartclass course videos.

Usage:
  python collect_ncut_course_videos.py "https://ncut.smartclass.cn/..." --output-dir out
  python collect_ncut_course_videos.py --list-classrooms --output-dir out
  python collect_ncut_course_videos.py --course-id COURSEID --output-dir out --extract-existing
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
EXTRACT_SCRIPT = SCRIPT_DIR / "extract_ncut_classroom.py"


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


def load_extract_module():
    spec = importlib.util.spec_from_file_location("extract_ncut_classroom", EXTRACT_SCRIPT)
    if spec is None or spec.loader is None:
        raise SystemExit(f"Cannot load helper script: {EXTRACT_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("url", nargs="?", default="",
                        help="NCUT URL or course identifier")
    parser.add_argument("--output-dir", default="ncut_course_output",
                        help="Base output directory")
    parser.add_argument("--course-id", default="",
                        help="Course ID to filter videos (overrides URL parsing)")
    parser.add_argument("--list-classrooms", action="store_true",
                        help="List available classrooms/courses")
    parser.add_argument("--extract-existing", action="store_true",
                        help="Extract all videos in the course")
    parser.add_argument("--skip-existing", action="store_true",
                        help="Skip extraction when metadata.json exists")
    parser.add_argument("--only-video-ids", default="",
                        help="Comma-separated video IDs to extract")
    parser.add_argument("--exclude-video-ids", default="",
                        help="Comma-separated video IDs to skip")
    parser.add_argument("--browser-runtime-auth", action="store_true",
                        help="Launch browser for CAS SSO login")
    parser.add_argument("--browser-runtime-profile-dir", default="",
                        help="Persistent profile directory")
    parser.add_argument("--browser-login-timeout", type=int, default=180)
    parser.add_argument("--preferred-stream", choices=["teacher", "ppt", "auto"],
                        default="teacher")
    parser.add_argument("--extract-ppt-outline", action="store_true")
    parser.add_argument("--export-markdown-note", action="store_true")
    parser.add_argument("--markdown-note-mode",
                        choices=["final", "final-lite", "final-explained"],
                        default="final-explained")
    parser.add_argument("--start-date", default="",
                        help="Start date filter (YYYY-MM-DD)")
    parser.add_argument("--end-date", default="",
                        help="End date filter (YYYY-MM-DD)")
    return parser.parse_args()


def parse_id_csv(raw: str) -> set[str]:
    return {part.strip() for part in raw.split(",") if part.strip()}


def parse_ncut_url_params(url: str) -> dict[str, str]:
    """Extract query params from any NCUT URL."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    result: dict[str, str] = {}
    for key in ("CourseID", "course_id", "courseId",
                "videoID", "video_id", "VideoID",
                "NewId", "new_id", "newId"):
        if key in query and query[key]:
            result[key] = query[key][0]
    return result


def fetch_video_list(extract_mod, ncut: Any, course_id: str = "",
                     page_size: int = 100) -> list[dict[str, Any]]:
    """Fetch all videos for a course, handling pagination."""
    all_items: list[dict[str, Any]] = []
    page = 1
    while True:
        items = extract_mod.fetch_video_list(ncut, course_id, page, page_size)
        if not items:
            break
        all_items.extend(items)
        if len(items) < page_size:
            break
        page += 1
    return all_items


def print_video_summary(items: list[dict[str, Any]]) -> None:
    """Print a human-readable video summary."""
    def get(obj: dict[str, Any], *names: str) -> Any:
        for name in names:
            val = obj.get(name)
            if val is not None:
                return val
            for key in obj:
                if key.lower() == name.lower():
                    return obj[key]
        return None

    if not items:
        print(json.dumps({"status": "ok", "total_videos": 0}, ensure_ascii=False))
        return

    summary = {
        "total_videos": len(items),
        "videos": [],
    }
    for item in items:
        video_id = get(item, "videoID", "VideoID", "id", "ID")
        title = get(item, "title", "Title", "sub_title", "SubTitle", "videoTitle")
        course_name = get(item, "course_title", "CourseTitle", "courseName", "CourseName")
        teacher = get(item, "lecturer_name", "LecturerName", "teacherName", "TeacherName")
        start = get(item, "start_time", "StartTime", "class_begin", "ClassBegin")

        summary["videos"].append({
            "video_id": str(video_id or ""),
            "title": str(title or ""),
            "course": str(course_name or ""),
            "teacher": str(teacher or ""),
            "date": str(start or ""),
        })

    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main() -> None:
    configure_utf8_stdio()
    args = parse_args()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    extract_mod = load_extract_module()

    # Determine course ID from args or URL
    course_id = args.course_id
    url_params: dict[str, str] = {}
    if args.url:
        url_params = parse_ncut_url_params(args.url)
        if not course_id:
            course_id = url_params.get("CourseID", url_params.get("course_id",
                                     url_params.get("courseId", "")))

    # Build session
    ncut = extract_mod.build_session(
        allow_runtime_auth=args.browser_runtime_auth,
        runtime_profile_dir=Path(args.browser_runtime_profile_dir) if args.browser_runtime_profile_dir else None,
        runtime_login_timeout=args.browser_login_timeout,
    )

    # List classrooms mode
    if args.list_classrooms:
        try:
            data = ncut.api_get("/classroom/getclassrooms2", {
                "PageSize": "100", "PageNumber": "1",
                "page": "1", "rows": "100",
            })
            result = data
            if isinstance(data, dict):
                result = data.get("data", data.get("Data", data))
            classrooms = result if isinstance(result, list) else []
            print(json.dumps({
                "status": "ok",
                "classrooms": [
                    {"id": c.get("id", c.get("ID", "")),
                     "name": c.get("name", c.get("Name", "")),
                     "courseId": c.get("courseID", c.get("CourseID", ""))}
                    for c in classrooms if isinstance(c, dict)
                ],
            }, ensure_ascii=False, indent=2))
        except Exception as e:
            print(json.dumps({"status": "error", "error": str(e)}, ensure_ascii=False))
        return

    # Fetch video list
    if not course_id:
        # List all videos
        items = fetch_video_list(extract_mod, ncut)
    else:
        items = fetch_video_list(extract_mod, ncut, course_id)

    if not items:
        print(json.dumps({
            "status": "ok",
            "course_id": course_id or "all",
            "total_videos": 0,
            "message": "No videos found",
        }, ensure_ascii=False))
        return

    # Apply filters
    only_ids = parse_id_csv(args.only_video_ids)
    exclude_ids = parse_id_csv(args.exclude_video_ids)

    def get_video_id(item: dict[str, Any]) -> str:
        for key in ("videoID", "VideoID", "id", "ID"):
            val = item.get(key)
            if val is not None:
                return str(val)
        return ""

    if only_ids:
        items = [it for it in items if get_video_id(it) in only_ids]
    if exclude_ids:
        items = [it for it in items if get_video_id(it) not in exclude_ids]

    # Date filter
    if args.start_date:
        items = [it for it in items if str(it.get("start_time", it.get("StartTime", "")))[:10] >= args.start_date]
    if args.end_date:
        items = [it for it in items if str(it.get("start_time", it.get("StartTime", "")))[:10] <= args.end_date]

    # Print summary
    print_video_summary(items)

    # Extract all if requested
    if not args.extract_existing:
        return

    # Batch extraction
    lessons_dir = output_dir / "lessons"
    lessons_dir.mkdir(parents=True, exist_ok=True)

    extract_status_counter: Counter[str] = Counter()
    extracted_count = 0
    skipped_existing_count = 0
    failed_videos: list[dict[str, Any]] = []

    for item in items:
        vid = get_video_id(item)
        if not vid:
            continue

        lesson_dir = lessons_dir / vid
        metadata_path = lesson_dir / "metadata.json"

        if args.skip_existing and metadata_path.exists():
            skipped_existing_count += 1
            print(f"skip {vid} (already exists)")
            continue

        lesson_dir.mkdir(parents=True, exist_ok=True)
        title = item.get("title", item.get("Title", item.get("sub_title", "")))

        cmd = [
            sys.executable,
            str(EXTRACT_SCRIPT),
            f"videoID={vid}",
            "--output-dir", str(lesson_dir),
        ]
        if args.browser_runtime_auth:
            cmd.append("--browser-runtime-auth")
        if args.browser_runtime_profile_dir:
            cmd.extend(["--browser-runtime-profile-dir", args.browser_runtime_profile_dir])
        if args.browser_login_timeout:
            cmd.extend(["--browser-login-timeout", str(args.browser_login_timeout)])
        if args.extract_ppt_outline:
            cmd.append("--extract-ppt-outline")
        if args.export_markdown_note:
            cmd.append("--export-markdown-note")
            cmd.extend(["--markdown-note-mode", args.markdown_note_mode])

        completed = subprocess.run(
            cmd, check=False, capture_output=True, text=True,
            encoding="utf-8", env=utf8_env(),
        )

        if completed.returncode != 0:
            failed_videos.append({
                "video_id": vid,
                "title": str(title),
                "error": (completed.stderr or completed.stdout or "").strip(),
            })
            print(f"extract {vid} {title} failed")
            continue

        extracted_count += 1
        status = "ok"
        try:
            result = json.loads(completed.stdout)
            rd = result.get("replay_diagnosis", {})
            if isinstance(rd, dict):
                status = rd.get("status", "ok")
            elif isinstance(rd, str):
                status = rd
        except json.JSONDecodeError:
            status = "unknown"
        extract_status_counter[status] += 1
        print(f"extract {vid} {title} {status}")

    extract_summary = {
        "course_id": course_id or "all",
        "total_videos": len(items),
        "extracted_count": extracted_count,
        "skipped_existing_count": skipped_existing_count,
        "failed_count": len(failed_videos),
        "status_counts": dict(extract_status_counter),
        "failed_videos": failed_videos,
    }
    (output_dir / "course_extract_summary.json").write_text(
        json.dumps(extract_summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(extract_summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
