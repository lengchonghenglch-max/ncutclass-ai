# ncutclass

这个文件夹是从原项目里整理出来的 NCUT 课堂内容整理独立包。进入 `D:\class  agent\ncutclass` 后，可以直接运行 NCUT 回放提取、音频转写、总结生成、质量校验，以及可选同步到 Obsidian vault。

## 目录说明

- `scripts/`：核心脚本
- `.env`：已复制的本地环境变量文件
- `requirements.txt`：本目录独立依赖清单
- `run_ncut_pipeline.ps1`：一键跑完整流程
- `run_ncut_pipeline.cmd`：Windows 双击/命令行入口
- `check_ncutclass.ps1`：环境和流程自检脚本
- `run_20260531_newid_b32f162e/`：现有样例输出，可用于回放测试

## 首次使用

在这个目录打开终端：

```powershell
cd "D:\class  agent\ncutclass"
pip install -r requirements.txt
playwright install chromium
```

如果 `ffmpeg` 还没装，需要先确保 `ffmpeg` 在 `PATH` 里。

## 一键跑完整流程

```powershell
.\run_ncut_pipeline.ps1 -Source "https://ncut.smartclass.cn/PlayPages/Video.aspx?NewID=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" -OutputDir "run_demo"
```

也可以直接：

```cmd
run_ncut_pipeline.cmd "videoID=xxxxxxxx" "run_demo"
```

流程内容：

1. 提取 NCUT 回放元数据和播放地址
2. 必要时弹出浏览器，完成 NCUT 登录
3. 本地提取音频
4. DashScope `paraformer-v2` 转写
5. `qwen-plus` 按课堂知识梳理/考试重点模板生成 `lesson_note.md`
6. 运行 `validate_final_note.py` 做硬校验

## 可选同步到 vault

```powershell
.\run_ncut_pipeline.ps1 -Source "videoID=xxxxxxxx" -OutputDir "run_demo" -SyncVault -VaultDir "D:\class  agent\vault"
```

## 单步命令

提取：

```powershell
python scripts\extract_ncut_classroom.py "videoID=xxxxxxxx" --output-dir test_out --browser-runtime-auth --export-markdown-note --markdown-note-mode final-explained
```

转写和总结：

```powershell
python scripts\transcribe_dashscope.py test_out\metadata.json --output-dir test_out
```

校验：

```powershell
python scripts\validate_final_note.py test_out\lesson_note.md --json
```

## 自检

```powershell
.\check_ncutclass.ps1
```

这会检查：

- Python 和关键包
- `ffmpeg`
- 主要脚本是否可编译
- 样例 transcript 的“跳过转写”回放是否能成功生成和校验 `lesson_note.md`
