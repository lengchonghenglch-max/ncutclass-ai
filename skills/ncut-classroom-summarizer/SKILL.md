---
name: ncut-classroom-summarizer
description: Extract NCUT smartclass video replay artifacts from ncut.smartclass.cn by reusing a local Chromium login session (CAS SSO). Use when Codex needs replay metadata, course-transcript files, optional PPT auxiliary artifacts, replay-ready video lists, or a standalone semantic rebuild packet / final lesson note.
---

# NCUT Classroom Summarizer

Use this skill for:

- one `ncut.smartclass.cn` video page URL
- one video ID or CourseID

Assume commands run from this skill root. Otherwise use the absolute path to `scripts/`.

## Core Boundary

- Let scripts handle authentication, extraction, replay diagnosis, caching, and artifact writes.
- Let the agent handle course alignment, concept confirmation, terminology correction, and final prose reconstruction.
- Treat deterministic note output as a seed unless semantic rebuild is explicitly completed.

## Platform Info

- **URL**: `https://ncut.smartclass.cn`
- **Auth**: CAS SSO (`sso.ncut.edu.cn`)
- **API auth**: `csrkToken` cookie/query parameter
- **Credentials**: `ncut` + student/teacher ID number
- **School ID**: 2049 (北方工业大学)

## Authentication

The first run requires browser-based login to establish a session:

```powershell
python scripts\extract_ncut_classroom.py "<video-url>" --output-dir "<output-dir>" --browser-runtime-auth
```

A Chrome window will open. Complete the CAS SSO login (ncut + 学号/工号), then extraction proceeds automatically. The session is cached for reuse:

```json
%USERPROFILE%\.codex\cache\ncut\session.json
```

Subsequent runs reuse the cached session without opening a browser:

```powershell
python scripts\extract_ncut_classroom.py "<video-url>" --output-dir "<output-dir>"
```

## Main Commands

Single video extraction:

```powershell
python scripts\extract_ncut_classroom.py "https://ncut.smartclass.cn/..." --output-dir "<output-dir>"
python scripts\extract_ncut_classroom.py "videoID=<numeric-id>" --output-dir "<output-dir>"
```

List available classrooms:

```powershell
python scripts\collect_ncut_course_videos.py --list-classrooms --browser-runtime-auth
```

List videos for a course:

```powershell
python scripts\collect_ncut_course_videos.py --course-id <CourseID> --output-dir "<output-dir>"
```

Batch extract all videos in a course:

```powershell
python scripts\collect_ncut_course_videos.py --course-id <CourseID> --output-dir "<output-dir>" --extract-existing --skip-existing
```

## Video Stream URL Discovery

When the video detail API doesn't return direct playback URLs (common on PowerCreator platforms), the extract script runs a multi-strategy discovery pipeline:

1. **API: `/Webapi/V1/Video/GetPlayUrl`** — primary endpoint for playable URLs
2. **API: `/Webapi/V1/Video/GetVideoPlayInfo`** — stream info with multi-stream support
3. **API: `/Video/GetPlayUrl`** — legacy endpoint (NewId-based)
4. **API: `/Webapi/V1/Video/GetVideoStreamInfo`** — alternative stream info
5. **Page scraping** — fetches the playback page and extracts video/m3u8/mp4 URLs from HTML and embedded JS configs

Results are stored in `metadata.json` under `playback_urls` (keyed by stream kind: `teacher`, `ppt`) and `stream_discovery` (full discovery trace with source attribution).

### Video Download

Use `--download-video` to download the replay video after URL discovery:

```powershell
python scripts\extract_ncut_classroom.py "<video-url>" --output-dir "<output-dir>" --download-video
```

Stream selection is controlled by `--preferred-stream`:

```powershell
# Download teacher camera stream (default)
python scripts\extract_ncut_classroom.py "videoID=37332504" --output-dir out --download-video

# Prefer PPT/screen stream
python scripts\extract_ncut_classroom.py "videoID=37332504" --output-dir out --download-video --preferred-stream ppt
```

The downloaded video is saved as `video.mp4` (or `.m3u8` / `.flv` depending on source format) in the output directory.

## AI Semantic Rebuild Workflow

The markdown note pipeline is designed as a **two-phase workflow**: scripts handle deterministic artifact generation, the AI agent handles semantic reconstruction.

### Phase 1: Artifact Generation (Script)

Run extraction with markdown note export:

```powershell
python scripts\extract_ncut_classroom.py "<video-url>" --output-dir "<output-dir>" --export-markdown-note --markdown-note-mode "final-explained"
```

Three modes are available:

| Mode | Behavior |
|------|----------|
| `final` | Shortest prompt, suitable when the agent already knows the workflow |
| `final-lite` | Lighter prompt, fewer constraints |
| `final-explained` | Full constraint prompt with detailed instructions (recommended) |

The script produces:

- `transcript.json` / `transcript.txt` — structured and plain-text transcripts
- `semantic_rebuild/semantic_rebuild_input.json` — structured input packet with sections, affairs, review items, and replay diagnosis
- `semantic_rebuild/semantic_rebuild_prompt.md` — agent-facing prompt with writing constraints
- A seed `lesson_note.md` — diagnostic placeholder (not the final note)

For `final` / `final-lite` / `final-explained` modes, the script returns `status: "pending_semantic"` — it intentionally does not write the final note, delegating that to the AI agent.

### Phase 2: Semantic Reconstruction (AI Agent)

The AI agent must:

1. **Read `transcript.txt` in full** before writing — this is non-negotiable
2. Read `semantic_rebuild/semantic_rebuild_input.json` for section time windows, detected affairs, and review items
3. Read `semantic_rebuild/semantic_rebuild_prompt.md` for writing constraints
4. Write `lesson_note.md` with these requirements:
   - YAML frontmatter (source, course, lecturer, date, video_id, platform)
   - Accurate section headings with time ranges
   - Real knowledge content: definitions, derivations, formulas ($...$ or $$...$$), examples, comparisons
   - Course affairs with only high-confidence conclusions (uncertain items → 待核对)
   - No internal artifact markers (代表性表达, 转写分段, seed_bullets, etc.)
   - No raw ASR snippets quoted as evidence
   - Student-facing finished prose, not diagnostic notes

### Phase 3: Quality Gates

After the agent writes `lesson_note.md`, run two quality checks:

**Hard gate — validate:**
```powershell
python scripts\validate_final_note.py "<lesson_note.md>" --json
```

Checks for: internal artifact markers, generic boilerplate, short quoted ASR snippets, weak generated headings. Returns `{"ok": true, "issues": []}` on pass. Must pass before proceeding.

**Soft gate — review:**
```powershell
python scripts\review_final_note.py --note "<lesson_note.md>" --semantic-input "<semantic_rebuild_input.json>" --output-dir "<review-dir>" --json
```

Creates `final_note_review/final_note_review_input.json` and `final_note_review_prompt.md`. The review prompt asks an independent reviewer to check: coverage completeness, semantic quality, domain specificity, affairs accuracy, teacher emphasis capture, unsupported claims, and graph safety. Can be run by a separate AI agent for independent review.

### Complete Workflow Summary

```
extract_ncut_classroom.py  →  transcript.txt + semantic_rebuild/
        │
        ├── platform transcript missing/insufficient?
        │       │
        │       ▼
        │   transcribe_ncut_video.py  →  cloud ASR transcript
        │       │
        │       ▼
        │   re-run extract_ncut_classroom.py (now with transcript)
        │
        ▼
   AI Agent reads all artifacts, writes lesson_note.md
        │
        ▼
   validate_final_note.py  →  hard gate (must pass)
        │
        ▼
   review_final_note.py    →  review packet (optional independent review)
        │
        ▼
   lesson_note.md ready for Obsidian vault
```

## Required Replay Diagnosis

Before building any note, the script must produce one `replay_diagnosis` and route the replay into exactly one of:

- `waiting_transcript` — no transcript available yet
- `partial_transcript` — transcript coverage < 35%
- `transcript_only` — transcript is sufficient for semantic rebuild

## Transcript Source

The NCUT platform provides ASR/subtitle transcription via:

- `/Webapi/V1/VideoAudioTranscodeResult/GetResultsByVideoGuid`
- `/VoiceTranscription/QueryContentAudit` (fallback)

Transcript segments are saved as `transcript.json` and `transcript.txt` in the output directory.

### Cloud ASR Fallback (Baidu AI Cloud)

When the platform transcript is missing (`waiting_transcript`) or coverage is too low (`partial_transcript`), use the cloud ASR pipeline to generate a transcript from the video stream:

**Prerequisites:**
1. Baidu AI Cloud account with Speech service enabled ([console](https://console.bce.baidu.com/ai/#/ai/speech/overview))
2. Set credentials as environment variables:
   ```powershell
   $env:BAIDU_ASR_API_KEY = "your-api-key"
   $env:BAIDU_ASR_SECRET_KEY = "your-secret-key"
   ```
3. `ffmpeg` installed and on PATH

**Workflow:**

```powershell
# Step 1: Extract metadata and discover video stream URL
python scripts\extract_ncut_classroom.py "videoID=37332504" --output-dir out

# Step 2: Run cloud ASR (reads metadata.json for video URL + session)
python scripts\transcribe_ncut_video.py out\metadata.json --output-dir out

# Step 3: Re-run extraction to use the new transcript
python scripts\extract_ncut_classroom.py "videoID=37332504" --output-dir out --export-markdown-note
```

The transcribe script:
- Discovers video stream URLs using the same multi-strategy pipeline as the extractor
- Extracts audio via `ffmpeg` (16kHz mono AAC, audio-only — no full video download)
- Uploads to Baidu Cloud long-audio ASR (free tier: ~5 hours/day)
- Polls for completion (typically 2-5 minutes for a 2-hour video)
- Saves `transcript.json` and `transcript.txt` in the output directory
- Cleans up the temporary audio file by default (use `--keep-audio` to preserve)

Options:
```powershell
# Keep extracted audio file
python scripts\transcribe_ncut_video.py out\metadata.json --output-dir out --keep-audio

# Limit audio duration for testing (first 60 seconds)
python scripts\transcribe_ncut_video.py out\metadata.json --output-dir out --audio-duration-limit 60
```

## Semantic Rebuild Rules

Same as BUAA summarizer:
- Read the full `transcript.txt` before writing the final note
- Do not quote ASR snippets or expose internal artifacts
- Correct obvious ASR term errors when course context makes the intended term clear
- Keep time markers visible in each section
- Keep math as `$...$` or `$$...$$`
- Capture high-value classroom signals: exams, homework, deadlines, teacher emphasis

## Authoring Contract

Same as BUAA summarizer: write finished student-facing notes, not seed notes or diagnostic drafts.

## Output Integration with obsidian-course-vault

The `obsidian-course-vault` skill reads extraction artifacts from the filesystem. NCUT output follows the same artifact layout:

- `metadata.json` — course/video metadata
- `transcript.json` — segmented transcript with timestamps
- `transcript.txt` — plain text transcript
- `ppt_outline/` — (optional) PPT frame OCR output
- `semantic_rebuild/` — (optional) semantic rebuild packet

The obsidian skill can consume NCUT artifacts without modification.

### Vault Setup

Initialize the Obsidian vault and add an NCUT course:

```powershell
# One-time vault initialization
python ../obsidian-course-vault/scripts/init_obsidian_course_vault.py --obsidian-dir "<obsidian-install-dir>" --vault-dir "<vault-dir>"

# Add a course for NCUT notes
python ../obsidian-course-vault/scripts/add_course.py --vault-dir "<vault-dir>" --course-name "<course-name>"
```

Set `ncut_course_id` in the generated `course-config.json` to enable NCUT replay sync.

### Maintenance

Run after extraction to refresh trackers, sync replays, and update course overview:

```powershell
python ../obsidian-course-vault/scripts/maintain_obsidian_course.py --vault-dir "<vault-dir>" --course-name "<course-name>" --skip-buaa-sync
```

The maintain script recognizes `source: "ncut-classroom-summarizer"` in lesson frontmatter as equivalent to semantic rebuild completion. NCUT notes pass through the same `validate_final_note.py` and `review_final_note.py` quality gates as BUAA notes.

### Manual Lesson Placement

After AI semantic rebuild completes, copy the final `lesson_note.md` into the vault:

```
<vault-dir>/01-Courses/<course-name>/课次/<date> <lesson-title>.md
```

The next `maintain_obsidian_course.py` run will pick up the note, normalize its frontmatter, and include it in course trackers.

## Failure Rules

- If transcript is missing, keep extraction artifacts but do not invent a formal lesson note.
- If transcript is empty or near-empty, keep in waiting/backlog.
- If session/CSRF token expires, rerun with `--browser-runtime-auth`.

On Windows, prefer a UTF-8 shell when validating generated files.
