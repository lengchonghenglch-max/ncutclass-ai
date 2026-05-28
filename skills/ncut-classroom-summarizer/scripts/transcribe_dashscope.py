#!/usr/bin/env python3
"""
DashScope 端到端转写流水线 — 替代 Aliyun ASR WebSocket (nls-gateway)

流程:
  metadata.json → 提取音频 → dashscope paraformer-v2 异步转写 → qwen-plus 章节/摘要 → lesson_note.md → validate → Obsidian

对比 Aliyun ASR WebSocket:
  - 转写: 1:1 实时流式 → 异步文件转写, ~5-10min (105min视频)
  - 输出: 纯文本 → 转写 + 章节 + 摘要 + 要点 + 术语校正
  - 部署: 无需 WebSocket 长连接, 更稳定
"""

from __future__ import annotations

import argparse
import io
import sys
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import dashscope
import requests

# Load .env if available (python-dotenv optional)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ── 复用现有工具 ──

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from extract_ncut_classroom import format_seconds, write_text, sanitize_filename
from transcribe_ncut_video import extract_audio_from_video, discover_video_url


# ── 修复 Windows 终端编码 ──

def _fix_stdio():
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    # Force UTF-8 for print()
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

_fix_stdio()


# ── 配置 ──

DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY", "")
dashscope.api_key = DASHSCOPE_API_KEY

OUTPUT_DIR_DEFAULT = "test_out"


# ════════════════════════════════════════════════════════════
# 第一步: 音频准备 + 上传
# ════════════════════════════════════════════════════════════

def upload_audio(audio_path: str) -> str:
    """上传音频到 dashscope, 返回公网可访问的 URL"""
    print(f"[UPLOAD] Uploading {audio_path}...")

    resp = dashscope.Files.upload(file_path=audio_path, purpose="inference")
    if resp.status_code != 200:
        raise RuntimeError(f"Upload failed: {resp}")

    file_id = resp.output.get("uploaded_files", [{}])[0].get("file_id", "")
    if not file_id:
        raise RuntimeError("No file_id in upload response")

    # 获取完整信息(含 URL)
    info = dashscope.Files.get(file_id=file_id)
    file_url = info.output.get("url", "")
    if not file_url:
        raise RuntimeError("No URL in file info")

    size = info.output.get("size", 0)
    print(f"[UPLOAD] OK file_id={file_id}, size={size/1024/1024:.1f}MB")
    return file_url


# ════════════════════════════════════════════════════════════
# 第二步: paraformer-v2 转写
# ════════════════════════════════════════════════════════════

def run_transcription(file_url: str) -> dict[str, Any]:
    """提交异步转写并等待完成, 返回结构化转写结果"""
    from dashscope.audio.asr import Transcription

    print(f"[ASR] Submitting paraformer-v2 transcription...")

    task = Transcription.async_call(
        model="paraformer-v2",
        file_urls=[file_url],
        language_hints=["zh"],
        diarization_enabled=True,
        disfluency_removal_enabled=True,
    )

    if task.status_code != 200:
        raise RuntimeError(f"Transcription submit failed: {task}")

    task_id = task.output.task_id
    print(f"[ASR] Task ID: {task_id}, waiting...")

    result = Transcription.wait(task=task_id, timeout=3600)
    if result.status_code != 200:
        raise RuntimeError(f"Transcription failed: {getattr(result, 'message', 'N/A')}")

    # 下载结果
    transcription_url = result.output["results"][0]["transcription_url"]
    print(f"[ASR] Downloading result...")
    resp = requests.get(transcription_url, timeout=60)
    resp.raise_for_status()
    data = resp.json()

    # 统计
    sentences = extract_sentences(data)
    print(f"[ASR] OK {len(sentences)} sentences")
    return data


def extract_sentences(transcript_data: dict) -> list[dict[str, Any]]:
    """从转写结果提取统一格式的句子列表"""
    segments: list[dict[str, Any]] = []

    # paraformer-v2 格式: transcripts[].sentences[]
    for t in transcript_data.get("transcripts", []):
        for s in t.get("sentences", []):
            segments.append({
                "begin_sec": float(s.get("begin_time", 0)) / 1000,
                "end_sec": float(s.get("end_time", 0)) / 1000,
                "text": s.get("text", ""),
                "speaker_id": str(s.get("speaker_id", t.get("speaker_id", ""))),
            })

    # 备用格式: sentences[]
    if not segments:
        for s in transcript_data.get("sentences", []):
            segments.append({
                "begin_sec": float(s.get("begin_time", 0)) / 1000,
                "end_sec": float(s.get("end_time", 0)) / 1000,
                "text": s.get("text", ""),
                "speaker_id": str(s.get("speaker_id", "")),
            })

    return segments


def format_transcript_text(segments: list[dict]) -> str:
    """格式化为可读文本"""
    lines = []
    for seg in segments:
        ts = format_seconds(seg["begin_sec"])
        speaker = seg.get("speaker_id", "")
        if speaker:
            lines.append(f"[{ts}] [{speaker}] {seg['text']}")
        else:
            lines.append(f"[{ts}] {seg['text']}")
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════
# 第三步: qwen-plus 章节/摘要/要点
# ════════════════════════════════════════════════════════════

SYSTEM_PROMPT = """你是课堂笔记整理助手。你将收到一段课程转录文本,请完成以下任务:

1. **章节分割**: 按知识点将课程分为若干章节,每个章节给出:
   - 章节标题
   - 时间范围(从原文本时间戳提取)
   - 章节内容摘要(2-3句)

2. **全文摘要**: 用一段话总结整节课的核心内容(100-200字)

3. **关键概念**: 列出本节课涉及的关键概念/术语列表

4. **课程事务**: 提取作业、考试、通知等事务性信息(如有)

5. **术语校正**: 如果发现 ASR 识别错误(如同音错字),标注出来

输出格式为 JSON:
```json
{
  "chapters": [{"title": "章节名", "start_sec": 0.0, "end_sec": 0.0, "summary": "内容摘要"}],
  "summary": "全文摘要",
  "keywords": ["概念1", "概念2"],
  "affairs": {"homework": [], "exams": [], "notices": []},
  "corrections": [{"original": "听错的内容", "corrected": "正确内容"}]
}
```"""


def analyze_transcript(full_text: str) -> dict[str, Any]:
    """用 qwen-plus 分析转写文本, 提取结构化信息"""
    print(f"[LLM] Analyzing transcript ({len(full_text)} chars)...")

    completion = dashscope.Generation.call(
        model="qwen-plus",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"以下是课程转录文本,请分析:\n\n{full_text[:100000]}"},
        ],
        result_format="message",
        temperature=0.3,
        max_tokens=8192,
    )

    if completion.status_code != 200:
        print(f"[LLM] Warning: call failed ({completion.status_code}), using fallback")
        return {
            "chapters": [{"title": "课程内容", "start_sec": 0, "end_sec": 0, "summary": ""}],
            "summary": "",
            "keywords": [],
            "affairs": {"homework": [], "exams": [], "notices": []},
            "corrections": [],
        }

    content = completion.output.choices[0].message.content

    # 提取 JSON
    json_match = re.search(r"```json\s*([\s\S]*?)\s*```", content)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    # 尝试直接解析
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass

    print("[LLM] Warning: could not parse JSON from LLM response, using fallback")
    return {
        "chapters": [{"title": "课程内容", "start_sec": 0, "end_sec": 0, "summary": ""}],
        "summary": content[:500] if content else "",
        "keywords": [],
        "affairs": {"homework": [], "exams": [], "notices": []},
        "corrections": [],
    }


# ════════════════════════════════════════════════════════════
# 第四步: 生成 lesson_note.md
# ════════════════════════════════════════════════════════════

def generate_lesson_note(
    meta: dict,
    segments: list[dict],
    analysis: dict,
    output_dir: Path,
) -> str:
    """生成符合 Obsidian 标准的 lesson_note.md"""
    course = meta.get("course_title", "未知课程")
    lecturer = meta.get("lecturer_name", "未知教师")
    video_id = meta.get("video_id", "")
    sub_title = meta.get("sub_title", "")
    duration = meta.get("duration", 0)
    start_date = meta.get("start_date", "")

    # 构建章节内容
    chapters_section = ""
    for ch in analysis.get("chapters", []):
        title = ch.get("title", "未命名章节")
        start = ch.get("start_sec", 0)
        end = ch.get("end_sec", 0)
        ts = f"{format_seconds(start)}–{format_seconds(end)}"
        summary = ch.get("summary", "")
        chapters_section += f"### {title} [{ts}]\n\n"
        if summary:
            chapters_section += f"{summary}\n\n"

    # 课程事务
    affairs = analysis.get("affairs", {})
    affairs_section = ""
    if affairs.get("homework"):
        affairs_section += "### 作业\n\n"
        for hw in affairs["homework"]:
            affairs_section += f"- {hw}\n"
        affairs_section += "\n"
    if affairs.get("exams"):
        affairs_section += "### 考试\n\n"
        for ex in affairs["exams"]:
            affairs_section += f"- {ex}\n"
        affairs_section += "\n"
    if affairs.get("notices"):
        affairs_section += "### 通知\n\n"
        for nt in affairs["notices"]:
            affairs_section += f"- {nt}\n"
        affairs_section += "\n"

    # 关键概念
    keywords = analysis.get("keywords", [])
    concepts_section = ""
    if keywords:
        for kw in keywords:
            concepts_section += f"- [[{kw}]]\n"

    # 术语校正
    corrections = analysis.get("corrections", [])
    corrections_section = ""
    if corrections:
        corrections_section += "\n## 术语校正\n\n"
        for c in corrections:
            orig = c.get("original", "")
            corr = c.get("corrected", "")
            corrections_section += f"- ~~{orig}~~ → **{corr}**\n"

    note = f"""---
type: lesson
course: {course}
title: {sub_title or f"{course} - {start_date}"}
date: {start_date}
video_id: {video_id}
duration: {format_seconds(duration)}
lecturer: {lecturer}
source: dashscope-transcription
concepts: {json.dumps(keywords, ensure_ascii=False)}
replay_diagnosis: transcript_ready
semantic_rebuild_completed: false
---

# {course}

## 本节主线

{analysis.get("summary", "")}

## 内容纪要

{chapters_section}
"""

    if affairs_section:
        note += f"## 课程事务\n\n{affairs_section}"

    if keywords:
        note += f"## 本节提到的概念\n\n{concepts_section}"

    note += corrections_section

    (output_dir / "lesson_note.md").write_text(note, encoding="utf-8")
    print(f"[NOTE] lesson_note.md written to {output_dir}")
    return note


# ════════════════════════════════════════════════════════════
# 第五步: Obsidian 集成
# ════════════════════════════════════════════════════════════

def init_obsidian_vault(vault_dir: Path, course_name: str):
    """初始化 Obsidian 知识库（如果尚未存在）"""
    vault_dir = Path(vault_dir)

    # 只初始化必要的目录结构
    dirs = [
        vault_dir / "01-Courses" / sanitize_filename(course_name),
        vault_dir / "02-Concepts" / sanitize_filename(course_name),
        vault_dir / "03-Admin",
        vault_dir / "04-Templates",
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)

    # 创建课程总览页（如果不存在）
    overview = vault_dir / "01-Courses" / sanitize_filename(course_name) / "00-课程总览.md"
    if not overview.exists():
        overview.write_text(f"""# {course_name}

## 课程信息
- 教师：
- 学期：
- 教材：

## 课次
""", encoding="utf-8")

    print(f"[OBSIDIAN] Vault initialized at {vault_dir}")
    return vault_dir


def sync_to_obsidian(
    vault_dir: Path,
    meta: dict,
    lesson_note_path: Path,
) -> bool:
    """将课程笔记同步到 Obsidian 知识库"""
    course = meta.get("course_title", "未知课程")
    start_date = meta.get("start_date", "")
    course_dir = vault_dir / "01-Courses" / sanitize_filename(course)

    # 复制 lesson note
    lesson_filename = f"{start_date or 'unknown'}_{meta.get('video_id', '')}.md"
    dest = course_dir / lesson_filename
    dest.write_text(lesson_note_path.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"[OBSIDIAN] Synced → {dest}")
    return True


# ════════════════════════════════════════════════════════════
# 主流程
# ════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="DashScope 端到端转写流水线")
    parser.add_argument("source", help="metadata.json 路径")
    parser.add_argument("--output-dir", default=OUTPUT_DIR_DEFAULT)
    parser.add_argument("--keep-audio", action="store_true", help="保留音频文件")
    parser.add_argument("--audio-duration-limit", type=int, default=0, help="限制音频时长")
    parser.add_argument("--skip-transcribe", action="store_true", help="跳过转写,只用已有 transcript.json")
    parser.add_argument("--vault-dir", default="", help="Obsidian vault 目录路径")
    parser.add_argument("--init-vault", action="store_true", help="初始化 Obsidian vault")
    args = parser.parse_args()

    if not DASHSCOPE_API_KEY:
        raise SystemExit("请设置 DASHSCOPE_API_KEY 环境变量")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── 加载元数据 ──
    meta = json.loads(Path(args.source).read_text(encoding="utf-8"))
    video_id = meta.get("video_id", "")

    # ── 第一步: 提取音频 ──
    segments = []
    transcript_data = None

    if not args.skip_transcribe:
        video_url = (
            meta.get("playback_urls", {}).get("teacher")
            or meta.get("playback_urls", {}).get("ppt")
            or ""
        )
        if not video_url:
            raise SystemExit("metadata.json 缺少 playback_urls")

        audio_path = output_dir / f"audio_{video_id}.m4a"
        if not extract_audio_from_video(video_url, audio_path, args.audio_duration_limit):
            raise SystemExit("音频提取失败")

        # ── 第二步: 上传 + 转写 ──
        file_url = upload_audio(str(audio_path))
        transcript_data = run_transcription(file_url)
        segments = extract_sentences(transcript_data)

        # 保存中间结果
        (output_dir / "transcript.json").write_text(
            json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        write_text(output_dir / "transcript.txt", format_transcript_text(segments))
        print(f"[SAVE] transcript.json / transcript.txt ({len(segments)} sentences)")

        if not args.keep_audio:
            audio_path.unlink()
    else:
        # 跳过转写, 读取已有的 transcript.json
        transcript_path = output_dir / "transcript.json"
        if not transcript_path.exists():
            raise SystemExit(f"{transcript_path} 不存在, 无法跳过转写")
        segments = json.loads(transcript_path.read_text(encoding="utf-8"))
        print(f"[SKIP] Loaded {len(segments)} segments from existing transcript.json")

    # ── 第三步: LLM 分析 ──
    full_text = "\n".join(s["text"] for s in segments)
    analysis = analyze_transcript(full_text)

    # 保存分析结果
    (output_dir / "analysis.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── 第四步: 生成笔记 ──
    generate_lesson_note(meta, segments, analysis, output_dir)

    # ── 第五步: Obsidian 同步 ──
    if args.vault_dir:
        vault = Path(args.vault_dir)
        if args.init_vault:
            init_obsidian_vault(vault, meta.get("course_title", "未知课程"))
        sync_to_obsidian(vault, meta, output_dir / "lesson_note.md")
    else:
        print("[INFO] 未指定 --vault-dir, 跳过 Obsidian 同步")

    print(f"\n[DONE] 全部完成! 输出目录: {output_dir.resolve()}")


if __name__ == "__main__":
    main()
