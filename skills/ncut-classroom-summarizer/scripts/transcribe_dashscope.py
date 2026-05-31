#!/usr/bin/env python3
"""
DashScope end-to-end transcription pipeline for NCUT classroom replay notes.

Flow:
  metadata.json -> extract audio -> DashScope paraformer-v2 ASR
  -> qwen-plus structured analysis -> lesson_note.md -> optional Obsidian sync
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import dashscope
import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from extract_ncut_classroom import format_seconds, sanitize_filename, write_text
from transcribe_ncut_video import extract_audio_from_video


def _fix_stdio() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if getattr(sys.stdout, "buffer", None):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if getattr(sys.stderr, "buffer", None):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


_fix_stdio()


DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY", "")
dashscope.api_key = DASHSCOPE_API_KEY

OUTPUT_DIR_DEFAULT = "test_out"


SYSTEM_PROMPT = """# 角色设定
你是一位专业的课堂学习助手，擅长从课堂录音转写文本中精准提取考试相关信息和系统梳理知识点，帮助学生高效复习备考。

# 核心任务
分析用户提供的课堂录音转写文本，完成以下两大工作：

1. 系统梳理本节课知识点、公式、定理、定义、例题与解题方法。
2. 最高优先级识别考试信息、老师强调内容、明确不考内容，并给出题型和分值倾向判断。

# 强约束
- 只能基于转写文本内容输出，不得编造课堂未讲内容。
- 如果没有考试信息，要明确写出“本节转写中没有发现明确考试信息”，但仍需完整输出知识梳理。
- 保留老师原话时，只能引用转写中出现过的内容。
- 公式要尽量还原标准写法；如果转写不完整，可以在“易错点/待核对”中说明，不要硬编。
- 输出必须是合法 JSON，不要输出 Markdown，不要输出额外解释。

# 输出 JSON Schema
```json
{
  "summary": "课程核心内容概述",
  "keywords": ["关键词1", "关键词2"],
  "course_overview": {
    "theme": "课程主题",
    "knowledge_point_count": 0,
    "exam_focus_count": 0
  },
  "knowledge_framework": {
    "theme": "本节课主题",
    "core_concepts": [
      {
        "name": "核心概念A",
        "definition_or_formula": ["定义/公式1"],
        "conditions": ["适用条件1"],
        "examples": ["典型例题或应用1"]
      }
    ],
    "extensions": ["延伸/拓展内容1"],
    "prerequisites": ["前置知识1"]
  },
  "knowledge_points": [
    {
      "name": "知识点名",
      "type": "概念/公式/定理/方法",
      "detail": "完整解释",
      "difficulty": "⭐/⭐⭐/⭐⭐⭐",
      "prerequisites": ["前置知识1", "前置知识2"]
    }
  ],
  "formulas": [
    {
      "name": "公式名称",
      "raw": "原始形式",
      "transforms": ["变形1", "变形2"],
      "conditions": "适用条件",
      "units": "单位或量纲；没有则写无"
    }
  ],
  "theorems": [
    {
      "name": "定理名称",
      "content": "定理内容",
      "proof_idea": "证明思路简述",
      "applications": ["应用场景1", "应用场景2"]
    }
  ],
  "definitions": [
    {
      "name": "定义名称",
      "strict": "严格表述",
      "intuitive": "直观理解",
      "pitfalls": ["易错点1", "易错点2"]
    }
  ],
  "examples": [
    {
      "id": "例1",
      "problem_type": "题型",
      "key_steps": ["步骤1", "步骤2"],
      "knowledge_points": ["涉及知识点1"],
      "pitfalls": ["易错点1"]
    }
  ],
  "exam_focuses": [
    {
      "content": "重点内容",
      "quote_or_context": "老师原话或上下文",
      "knowledge_point": "所属知识点",
      "importance": "⭐⭐⭐/⭐⭐/⭐",
      "question_type": "简答/论述/计算/选择/综合/待定",
      "score_estimate": "高/中/低"
    }
  ],
  "non_exam": ["明确不考内容1"],
  "cross_lesson_links": {
    "previous": ["与之前课程知识点的联系1"],
    "next": ["为后续课程铺垫的内容1"]
  },
  "review_advice": {
    "priority": ["优先复习建议1", "优先复习建议2"],
    "time_allocation": ["时间分配建议1", "时间分配建议2"],
    "self_check": ["自测问题1", "自测问题2"]
  },
  "affairs": {
    "homework": [],
    "exams": [],
    "notices": []
  },
  "corrections": [
    {
      "original": "ASR 原词",
      "corrected": "正确术语"
    }
  ]
}
```

# 考试重点识别提示
重点关注这类信号：
- “期末考试会考”“期末重点”“考试重点”“必考”“一定会考”
- “这个很重要”“注意”“强调”“反复强调”
- “往年考题”“历年真题”“出题点”
- “简答题”“论述题”“计算题”“选择题重点”
- “背诵”“记住”“掌握”“熟记”
- 老师明确说“不考”的内容
- 老师重复多次、明显加重语气的内容

# 排序要求
- `exam_focuses` 按重要程度从高到低排序。
- `knowledge_points` 优先覆盖课堂主线知识点，不要堆砌边缘闲谈。
"""


def upload_audio(audio_path: str) -> str:
    print(f"[UPLOAD] Uploading {audio_path}...")
    resp = dashscope.Files.upload(file_path=audio_path, purpose="inference")
    if resp.status_code != 200:
        raise RuntimeError(f"Upload failed: {resp}")

    file_id = resp.output.get("uploaded_files", [{}])[0].get("file_id", "")
    if not file_id:
        raise RuntimeError("No file_id in upload response")

    info = dashscope.Files.get(file_id=file_id)
    file_url = info.output.get("url", "")
    if not file_url:
        raise RuntimeError("No URL in file info")

    size = info.output.get("size", 0)
    print(f"[UPLOAD] OK file_id={file_id}, size={size / 1024 / 1024:.1f}MB")
    return file_url


def run_transcription(file_url: str) -> dict[str, Any]:
    from dashscope.audio.asr import Transcription

    print("[ASR] Submitting paraformer-v2 transcription...")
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

    transcription_url = result.output["results"][0]["transcription_url"]
    print("[ASR] Downloading result...")
    resp = requests.get(transcription_url, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    print(f"[ASR] OK {len(extract_sentences(data))} sentences")
    return data


def extract_sentences(transcript_data: dict[str, Any]) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []

    for transcript in transcript_data.get("transcripts", []):
        for sentence in transcript.get("sentences", []):
            segments.append(
                {
                    "begin_sec": float(sentence.get("begin_time", 0)) / 1000,
                    "end_sec": float(sentence.get("end_time", 0)) / 1000,
                    "text": sentence.get("text", ""),
                    "speaker_id": str(sentence.get("speaker_id", transcript.get("speaker_id", ""))),
                }
            )

    if not segments:
        for sentence in transcript_data.get("sentences", []):
            segments.append(
                {
                    "begin_sec": float(sentence.get("begin_time", 0)) / 1000,
                    "end_sec": float(sentence.get("end_time", 0)) / 1000,
                    "text": sentence.get("text", ""),
                    "speaker_id": str(sentence.get("speaker_id", "")),
                }
            )
    return segments


def format_transcript_text(segments: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for seg in segments:
        ts = format_seconds(seg["begin_sec"])
        speaker = seg.get("speaker_id", "")
        if speaker:
            lines.append(f"[{ts}] [{speaker}] {seg['text']}")
        else:
            lines.append(f"[{ts}] {seg['text']}")
    return "\n".join(lines)


def _fallback_analysis(summary: str = "") -> dict[str, Any]:
    return {
        "summary": summary,
        "keywords": [],
        "course_overview": {"theme": "", "knowledge_point_count": 0, "exam_focus_count": 0},
        "knowledge_framework": {"theme": "", "core_concepts": [], "extensions": [], "prerequisites": []},
        "knowledge_points": [],
        "formulas": [],
        "theorems": [],
        "definitions": [],
        "examples": [],
        "exam_focuses": [],
        "non_exam": [],
        "cross_lesson_links": {"previous": [], "next": []},
        "review_advice": {"priority": [], "time_allocation": [], "self_check": []},
        "affairs": {"homework": [], "exams": [], "notices": []},
        "corrections": [],
    }


def analyze_transcript(full_text: str) -> dict[str, Any]:
    print(f"[LLM] Analyzing transcript ({len(full_text)} chars)...")

    completion = dashscope.Generation.call(
        model="qwen-plus",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "以下是课堂录音转写文本，请按要求输出 JSON：\n\n" + full_text[:100000],
            },
        ],
        result_format="message",
        temperature=0.3,
        max_tokens=12000,
    )

    if completion.status_code != 200:
        print(f"[LLM] Warning: call failed ({completion.status_code}), using fallback")
        return _fallback_analysis()

    content = completion.output.choices[0].message.content
    json_match = re.search(r"```json\s*([\s\S]*?)\s*```", content)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass

    print("[LLM] Warning: could not parse JSON from LLM response, using fallback")
    return _fallback_analysis(summary=content[:500] if content else "")


def _blue(text: str) -> str:
    return f'<span style="color: #1d4ed8;">{text}</span>' if text else ""


def _red(text: str) -> str:
    return f'<span style="color: #dc2626;">{text}</span>' if text else ""


def _md(text: Any, default: str = "无") -> str:
    value = "" if text is None else str(text).strip()
    return value or default


def _join_list(items: Any, default: str = "无", sep: str = "；") -> str:
    if not items:
        return default
    values = [str(item).strip() for item in items if str(item).strip()]
    return sep.join(values) if values else default


def _table_cell(text: Any, default: str = "无") -> str:
    value = _md(text, default=default).replace("\n", "<br>")
    return value.replace("|", "\\|")


def _bullet_list(items: Any, default: str = "- 无") -> str:
    if not items:
        return default
    values = [str(item).strip() for item in items if str(item).strip()]
    return "\n".join(f"- {item}" for item in values) if values else default


def _numbered_list(items: Any, default: str = "1. 无") -> str:
    if not items:
        return default
    values = [str(item).strip() for item in items if str(item).strip()]
    return "\n".join(f"{index}. {item}" for index, item in enumerate(values, start=1)) if values else default


def _render_knowledge_framework(analysis: dict[str, Any]) -> str:
    framework = analysis.get("knowledge_framework", {}) or {}
    theme = _md(framework.get("theme") or analysis.get("course_overview", {}).get("theme"), "本节课")
    lines = [theme]

    for concept in framework.get("core_concepts", []) or []:
        name = _md(concept.get("name"))
        lines.append(f"├── {_blue(name)}")
        for item in concept.get("definition_or_formula", []) or []:
            lines.append(f"│   ├── 定义/公式：{item}")
        for item in concept.get("conditions", []) or []:
            lines.append(f"│   ├── 适用条件：{item}")
        for item in concept.get("examples", []) or []:
            lines.append(f"│   └── 典型例题：{item}")

    lines.append(f"├── 延伸/拓展内容：{_join_list(framework.get('extensions'), default='无')}")
    lines.append(f"└── 前置知识回顾：{_join_list(framework.get('prerequisites'), default='无')}")
    return "\n".join(lines)


def _render_formulas(analysis: dict[str, Any]) -> str:
    formulas = analysis.get("formulas", []) or []
    if not formulas:
        return "本节未提取到需要单列的公式。"

    chunks: list[str] = []
    for item in formulas:
        chunks.append(f"### {item.get('name') or '未命名公式'}")
        chunks.append("")
        chunks.append("```text")
        chunks.append(_md(item.get("raw")))
        chunks.append("```")
        chunks.append(f"- 变形：{_join_list(item.get('transforms'), default='无')}")
        chunks.append(f"- 适用条件：{_md(item.get('conditions'))}")
        chunks.append(f"- 单位：{_md(item.get('units'))}")
        chunks.append("")
    return "\n".join(chunks).rstrip()


def _render_theorems(analysis: dict[str, Any]) -> str:
    theorems = analysis.get("theorems", []) or []
    if not theorems:
        return "本节未提取到需要单列的定理。"

    chunks: list[str] = []
    for item in theorems:
        chunks.append(f"### {item.get('name') or '未命名定理'}")
        chunks.append(f"- 内容：{_md(item.get('content'))}")
        chunks.append(f"- 证明思路：{_md(item.get('proof_idea'))}")
        chunks.append(f"- 应用场景：{_join_list(item.get('applications'), default='无')}")
        chunks.append("")
    return "\n".join(chunks).rstrip()


def _render_definitions(analysis: dict[str, Any]) -> str:
    definitions = analysis.get("definitions", []) or []
    if not definitions:
        return "本节未提取到需要单列的定义。"

    chunks: list[str] = []
    for item in definitions:
        chunks.append(f"### {item.get('name') or '未命名定义'}")
        chunks.append(f"- 严格表述：{_md(item.get('strict'))}")
        chunks.append(f"- 直观理解：{_md(item.get('intuitive'))}")
        chunks.append(f"- 易错点：{_join_list(item.get('pitfalls'), default='无')}")
        chunks.append("")
    return "\n".join(chunks).rstrip()


def generate_lesson_note(meta: dict[str, Any], analysis: dict[str, Any], output_dir: Path) -> str:
    course = meta.get("course_title", "未知课程")
    lecturer = meta.get("lecturer_name", "未知教师")
    video_id = meta.get("video_id", "")
    sub_title = meta.get("sub_title", "")
    duration = meta.get("duration", 0)
    start_date = meta.get("start_date", "")

    keywords = analysis.get("keywords", []) or []
    course_overview = analysis.get("course_overview", {}) or {}
    knowledge_points = analysis.get("knowledge_points", []) or []
    exam_focuses = analysis.get("exam_focuses", []) or []
    non_exam = analysis.get("non_exam", []) or []
    cross_links = analysis.get("cross_lesson_links", {}) or {}
    review_advice = analysis.get("review_advice", {}) or {}
    affairs = analysis.get("affairs", {}) or {}
    corrections = analysis.get("corrections", []) or []

    knowledge_count = course_overview.get("knowledge_point_count") or len(knowledge_points)
    exam_count = course_overview.get("exam_focus_count") or len(exam_focuses)

    knowledge_rows = []
    for item in knowledge_points:
        knowledge_rows.append(
            "| "
            + " | ".join(
                [
                    _table_cell(_blue(item.get("name"))),
                    _table_cell(item.get("type")),
                    _table_cell(item.get("detail")),
                    _table_cell(item.get("difficulty")),
                    _table_cell(_join_list(item.get("prerequisites"), default="无")),
                ]
            )
            + " |"
        )
    knowledge_table = "\n".join(knowledge_rows) if knowledge_rows else "| 无 | 无 | 本节未提取到结构化知识点 | 无 | 无 |"

    example_rows = []
    for item in analysis.get("examples", []) or []:
        example_rows.append(
            "| "
            + " | ".join(
                [
                    _table_cell(item.get("id")),
                    _table_cell(item.get("problem_type")),
                    _table_cell(_join_list(item.get("key_steps"), default="无", sep="<br>")),
                    _table_cell(_join_list(item.get("knowledge_points"), default="无")),
                    _table_cell(_join_list(item.get("pitfalls"), default="无")),
                ]
            )
            + " |"
        )
    examples_table = "\n".join(example_rows) if example_rows else "| 无 | 无 | 本节未提取到明确例题 | 无 | 无 |"

    exam_rows = []
    for item in exam_focuses:
        exam_rows.append(
            "| "
            + " | ".join(
                [
                    _table_cell(_red(item.get("content"))),
                    _table_cell(item.get("quote_or_context")),
                    _table_cell(item.get("knowledge_point")),
                    _table_cell(item.get("importance")),
                    _table_cell(item.get("question_type")),
                    _table_cell(item.get("score_estimate")),
                ]
            )
            + " |"
        )
    if exam_rows:
        exam_table = "\n".join(exam_rows)
    else:
        exam_table = "| " + " | ".join(
            [
                _table_cell(_red("本节转写中没有发现明确考试信息")),
                "无",
                "无",
                "无",
                "待定",
                "低",
            ]
        ) + " |"

    affairs_parts = []
    if affairs.get("homework"):
        affairs_parts.append("### 作业\n\n" + _bullet_list(affairs.get("homework")))
    if affairs.get("exams"):
        affairs_parts.append("### 考试\n\n" + _bullet_list(affairs.get("exams")))
    if affairs.get("notices"):
        affairs_parts.append("### 通知\n\n" + _bullet_list(affairs.get("notices")))
    affairs_section = "\n\n".join(affairs_parts) if affairs_parts else "本节未提取到额外课程事务。"

    if corrections:
        corrections_section = "\n".join(
            f"- ~~{_md(item.get('original'))}~~ -> **{_md(item.get('corrected'))}**" for item in corrections
        )
    else:
        corrections_section = "本节未发现需要单列的术语校正。"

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

## 课程概览

- 课程主题：{_md(course_overview.get("theme") or course)}
- 授课日期：{_md(start_date)}
- 总时长：{format_seconds(duration)}
- 知识点数量：{knowledge_count}
- 考试重点数量：{exam_count}

## 知识框架图

```text
{_render_knowledge_framework(analysis)}
```

## 知识点详解

### 本节主线

{_md(analysis.get("summary"), "本节暂无可用摘要。")}

### 知识点详解清单

| 知识点 | 类型 | 详细内容 | 理解难度 | 关联前置知识 |
| --- | --- | --- | --- | --- |
{knowledge_table}

### 公式与定理汇总

#### 公式

{_render_formulas(analysis)}

#### 定理

{_render_theorems(analysis)}

#### 定义

{_render_definitions(analysis)}

### 例题与解题方法

| 题号 | 题型 | 解题关键步骤 | 涉及知识点 | 易错点 |
| --- | --- | --- | --- | --- |
{examples_table}

## 考试重点专区

| 重点内容 | 老师原话/上下文 | 所属知识点 | 重要等级 | 题型预测 | 分值预估 |
| --- | --- | --- | --- | --- | --- |
{exam_table}

## 明确不考内容

{_bullet_list(non_exam, default="- 本节转写中没有发现老师明确说明“不考”的内容。")}

## 跨节课关联

### 与之前课程知识点的联系

{_bullet_list(cross_links.get("previous"), default="- 本节未明确提到与前序课程的直接关联。")}

### 为后续课程铺垫的内容

{_bullet_list(cross_links.get("next"), default="- 本节未明确提到后续课程铺垫内容。")}

## 复习建议

1. 优先级排序
{_numbered_list(review_advice.get("priority"), default="1. 先掌握本节核心概念、公式和老师反复强调的内容。")}

2. 时间分配
{_numbered_list(review_advice.get("time_allocation"), default="1. 先分配时间梳理知识框架，再集中处理考试重点。")}

3. 自测清单
{_numbered_list(review_advice.get("self_check"), default="1. 复述本节主线，检查自己是否能独立解释核心公式和重点。")}

## 课程事务

{affairs_section}

## 本节提到的概念

{_bullet_list([f"[[{kw}]]" for kw in keywords], default="- 无")}

## 术语校正

{corrections_section}
"""

    (output_dir / "lesson_note.md").write_text(note, encoding="utf-8")
    print(f"[NOTE] lesson_note.md written to {output_dir}")
    return note


def init_obsidian_vault(vault_dir: Path, course_name: str) -> Path:
    vault_dir = Path(vault_dir)
    for path in [
        vault_dir / "01-Courses" / sanitize_filename(course_name),
        vault_dir / "02-Concepts" / sanitize_filename(course_name),
        vault_dir / "03-Admin",
        vault_dir / "04-Templates",
    ]:
        path.mkdir(parents=True, exist_ok=True)

    overview = vault_dir / "01-Courses" / sanitize_filename(course_name) / "00-课程总览.md"
    if not overview.exists():
        overview.write_text(
            f"# {course_name}\n\n## 课程信息\n- 教师：\n- 学期：\n- 教材：\n\n## 课次\n",
            encoding="utf-8",
        )

    print(f"[OBSIDIAN] Vault initialized at {vault_dir}")
    return vault_dir


def sync_to_obsidian(vault_dir: Path, meta: dict[str, Any], lesson_note_path: Path) -> bool:
    course = meta.get("course_title", "未知课程")
    start_date = meta.get("start_date", "")
    course_dir = vault_dir / "01-Courses" / sanitize_filename(course)
    course_dir.mkdir(parents=True, exist_ok=True)
    lesson_filename = f"{start_date or 'unknown'}_{meta.get('video_id', '')}.md"
    dest = course_dir / lesson_filename
    dest.write_text(lesson_note_path.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"[OBSIDIAN] Synced -> {dest}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="DashScope end-to-end transcription pipeline")
    parser.add_argument("source", help="Path to metadata.json")
    parser.add_argument("--output-dir", default=OUTPUT_DIR_DEFAULT)
    parser.add_argument("--keep-audio", action="store_true", help="Keep extracted audio file")
    parser.add_argument("--audio-duration-limit", type=int, default=0, help="Limit audio duration")
    parser.add_argument("--skip-transcribe", action="store_true", help="Use existing transcript.json")
    parser.add_argument("--vault-dir", default="", help="Obsidian vault path")
    parser.add_argument("--init-vault", action="store_true", help="Initialize Obsidian vault")
    args = parser.parse_args()

    if not DASHSCOPE_API_KEY:
        raise SystemExit("Please set DASHSCOPE_API_KEY")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    meta = json.loads(Path(args.source).read_text(encoding="utf-8"))
    video_id = meta.get("video_id", "")

    if not args.skip_transcribe:
        video_url = meta.get("playback_urls", {}).get("teacher") or meta.get("playback_urls", {}).get("ppt") or ""
        if not video_url:
            raise SystemExit("metadata.json is missing playback_urls")

        audio_path = output_dir / f"audio_{video_id}.m4a"
        if not extract_audio_from_video(video_url, audio_path, args.audio_duration_limit):
            raise SystemExit("Audio extraction failed")

        file_url = upload_audio(str(audio_path))
        transcript_data = run_transcription(file_url)
        segments = extract_sentences(transcript_data)

        (output_dir / "transcript.json").write_text(
            json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        write_text(output_dir / "transcript.txt", format_transcript_text(segments))
        print(f"[SAVE] transcript.json / transcript.txt ({len(segments)} sentences)")

        if not args.keep_audio and audio_path.exists():
            audio_path.unlink()
    else:
        transcript_path = output_dir / "transcript.json"
        if not transcript_path.exists():
            raise SystemExit(f"{transcript_path} does not exist, cannot skip transcription")
        segments = json.loads(transcript_path.read_text(encoding="utf-8"))
        print(f"[SKIP] Loaded {len(segments)} segments from existing transcript.json")

    full_text = "\n".join(seg.get("text", "") for seg in segments)
    analysis = analyze_transcript(full_text)
    (output_dir / "analysis.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    generate_lesson_note(meta, analysis, output_dir)

    if args.vault_dir:
        vault = Path(args.vault_dir)
        if args.init_vault:
            init_obsidian_vault(vault, meta.get("course_title", "未知课程"))
        sync_to_obsidian(vault, meta, output_dir / "lesson_note.md")
    else:
        print("[INFO] No --vault-dir specified, skipping Obsidian sync")

    print(f"\n[DONE] All finished. Output directory: {output_dir.resolve()}")


if __name__ == "__main__":
    main()
