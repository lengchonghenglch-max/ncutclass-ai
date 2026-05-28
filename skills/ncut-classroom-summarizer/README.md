# NCUT 课堂转录 → 笔记生成流水线

将北工大智慧教室回放视频自动转为结构化课程笔记（Obsidian 格式）。

## 流水线概览

```
metadata.json → 提取音频 → dashscope paraformer-v2(转写) → qwen-plus(分析) → lesson_note.md → Obsidian
```

## 快速开始（新终端）

### 1. 进入项目目录

```bash
cd "D:\class  agent\buaa-course-skills-main\buaa-course-skills-main\skills\ncut-classroom-summarizer"
```

### 2. 安装依赖

```bash
pip install requests dashscope websocket-client playwright python-dotenv
playwright install chromium
```

### 3. 配置环境变量

项目已自带 `.env` 文件（含 Key），脚本会自动加载。如果重新 clone 需手动创建：

```bash
cp .env.example .env
# 然后编辑 .env 填入你的 Key
```

### 4. 运行全套流程

```bash
# Step 1: 提取视频元数据（首次需浏览器认证）
python scripts/extract_ncut_classroom.py "videoID=37332504" --output-dir test_out --browser-runtime-auth

# Step 2: DashScope 转写 + 分析 + 生成笔记（推荐，~10分钟）
python scripts/transcribe_dashscope.py test_out/metadata.json --output-dir test_out

# 或：阿里云 ASR 回退方案
python scripts/transcribe_ncut_video.py test_out/metadata.json --provider aliyun --keep-audio --output-dir test_out

# Step 3: 质量验证
python scripts/validate_final_note.py test_out/lesson_note.md
```

### 5. 同步到 Obsidian

```bash
python scripts/transcribe_dashscope.py test_out/metadata.json --output-dir test_out --vault-dir "D:\class  agent\vault"
```

## 产物说明

| 文件 | 说明 |
|------|------|
| `test_out/lesson_note.md` | 最终课程笔记 |
| `test_out/transcript.txt` | ASR 转写全文 |
| `test_out/transcript.json` | 结构化转写（含时间戳） |
| `test_out/analysis.json` | qwen-plus 分析结果 |

## 两种 ASR 方案对比

| 特性 | DashScope (主) | 阿里云 ASR (回退) |
|------|---------------|-------------------|
| 耗时 (105min) | ~5-10 min | ~105 min (1:1 实时) |
| 输出 | 转写+章节+摘要+校正 | 纯转写 |
| 稳定性 | 异步文件，稳定 | WebSocket 流式 |
| LLM 分析 | 内置 qwen-plus | 需额外手动/Claude 处理 |

## 环境变量

所有 Key 配置在 `.env` 文件中（已加入 `.gitignore`，不会提交）：
- `DASHSCOPE_API_KEY` — DashScope 主流水线
- `ALIYUN_ACCESS_KEY_ID / SECRET / APP_KEY` — 阿里云 ASR 回退
- `BAIDU_ASR_API_KEY / SECRET_KEY` — 百度 ASR（旧方案）
