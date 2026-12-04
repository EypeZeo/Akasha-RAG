<p align="right"><b>简体中文</b> · <a href="docs/README.en.md">English</a> · <a href="docs/README.ja.md">日本語</a> · <a href="docs/README.fr.md">Français</a> · <a href="docs/README.de.md">Deutsch</a> · <a href="docs/README.ko.md">한국어</a> · <a href="docs/README.ru.md">Русский</a> · <a href="docs/README.hi.md">हिन्दी</a></p>

# Akasha-RAG · 多平台收藏夹 RAG 知识库

[![CI](https://github.com/EypeZeo/Akasha-RAG/actions/workflows/ci.yml/badge.svg)](https://github.com/EypeZeo/Akasha-RAG/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/EypeZeo/Akasha-RAG)](https://github.com/EypeZeo/Akasha-RAG/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Vite](https://img.shields.io/badge/Vite-6-646CFF?logo=vite&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-3-06B6D4?logo=tailwindcss&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![ChromaDB](https://img.shields.io/badge/ChromaDB-FF6B6B?logo=chromatic&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-2EAD33?logo=playwright&logoColor=white)

聚合多平台收藏夹，一键变成一个可以搜索、可以对话的私人知识库。

## 已支持的平台

| 平台 | 支持的收藏内容 |
| :---: | :---: |
| 抖音 | 短视频、图文 |
| 哔哩哔哩 | 视频 |
| 知乎 | 视频、图文内容（文章、回答等） |
| YouTube | 视频（稍后观看 / 喜欢的视频 / 自建播放列表；字幕优先，无字幕走语音转写） |

```mermaid
flowchart LR
    subgraph col["采集"]
        DY[抖音收藏夹]
        BILI[哔哩哔哩收藏夹]
        ZH[知乎收藏夹]
        YT[YouTube]
    end
    DY --> DL[下载音频<br/>yt-dlp]
    BILI --> DL
    YT --> CAP[可用字幕]
    CAP --> CHUNK
    YT -.-> DL
    DY --> IMG[图文笔记<br/>Qwen-VL 视觉提取]
    ZH --> TEXT[网页正文<br/>文章 / 回答 / 视频说明]
    DL --> ASR[语音转写<br/>DashScope ASR]
    ASR --> CHUNK[文本切块]
    IMG --> CHUNK
    TEXT --> CHUNK
    CHUNK --> EMBED[向量化<br/>Embedding]
    EMBED --> VDB[(ChromaDB)]
    VDB --> CHAT[RAG 对话]
```

## 快速开始

### 前置条件
- Windows 10 或更新（64 位，含 Windows Server 2016 及以上）

> 一键安装版本会自动准备好所有需要的东西——Python、Node.js、ffmpeg、后端环境、前端依赖、浏览器组件，不会改动你电脑本身的任何设置。用的是 Windows 7/8/8.1、Linux 或 macOS？请看下面的「手动安装」。
> 极少数机型（Windows Server Core、ARM64 芯片的 Windows 电脑）可能会遇到已知的兼容问题，详见下方「手动安装」路径。

### 安装

**一键安装（推荐，仅 Windows 10 及以上）**

```powershell
# 直接双击 start.bat 即可，第一次运行会自动下载好所有依赖。
# 过程中会显示下载进度，耐心等待跑完就行。
```

**手动安装（其他系统 / 想自己改代码的开发者）**

```powershell
# 后端
cd backend
pip install uv
uv sync --python 3.12
playwright install chromium
# 这条路径需要你自己安装一下 ffmpeg 并加到 PATH 里
# （一键安装版本会自动处理这一步，手动安装不会）

# 前端
cd ../frontend
npm ci
```

### 配置

第一次运行时，如果 `backend/.env` 还不存在，启动器会自动从 `.env.example` 帮你创建一份；然后你需要填两个 Key，服务才会正常启动。启动器只会提示"缺了哪个变量名""文件在哪"，不会把你填的密钥打印出来。Windows 上首次通过校验后，启动器会用当前 Windows 账号的 DPAPI 将它转换为 `backend/.env.dpapi` 并删除明文 `.env`；该文件不能在其他 Windows 账号或电脑上解密。

```powershell
cd backend
# 打开自动创建好的 .env 文件（也可以自己手动执行 copy .env.example .env），至少填这两项：
#   DASHSCOPE_API_KEY=你的阿里云百炼 API Key   （用于语音转写 + 向量化 + 图片识别）
#   DEEPSEEK_API_KEY=你的 DeepSeek API Key      （用于 AI 对话）
```

以后要修改这些配置时，先退出应用，删除 `backend/.env.dpapi`，再新建或编辑 `backend/.env`，下一次启动会重新校验并加密。不要同时保留两个文件。

### 网络边界

启动器只绑定 `127.0.0.1`。即使手动把 Uvicorn 绑定到 `0.0.0.0`，API 也会拒绝非本机客户端；不要通过改监听地址把收藏、登录和本地文件操作暴露到局域网。局域网访问需要单独的 HTTPS 与设备配对功能，尚未提供。

如果你的网络访问不了这些下载地址，可以设置 `AKASHA_RUNTIME_MIRROR=你的镜像根地址` 走镜像下载；镜像只是换个地方下载安装包本身，校验用的哈希值永远从官方地址获取，不会因为换了镜像就少一层安全检查。

### 启动

```powershell
# 一键启动（前后端一个窗口搞定，日志自动保存，起来后自动打开浏览器）
start.bat
```

也可以分开手动启动：`backend` 目录下 `uv run uvicorn app.main:app --reload --port 8000`，
`frontend` 目录下 `npm run dev`，然后打开 http://localhost:5173 。

> 在网页的「系统设置 → 终端语言」中选择启动窗口的语言，下次启动时生效。选择「自动」时，启动器优先读取环境变量 `AKASHA_LANG`，再读取系统语言，默认使用英文。环境预检和后端终端日志提供中文和英文。日志中的路径、名称和外部服务返回内容保留原文。

## 使用流程

1. 「平台登录」→ 选择抖音、哔哩哔哩、知乎或 YouTube 并按提示完成登录 → 各平台分别登录，互不影响
   （前三个平台是扫码；YouTube 会打开一个浏览器窗口，需要你自己在里面完成 Google 登录——本工具不代填账号密码）
   也可以在 YouTube 登录页从本机浏览器导入登录状态，或导入 `cookies.txt`。
2. 「同步」拉取收藏夹（已经同步过的话，再点一次会重新抓取一遍，并告诉你这次新增/减少了多少条）
3. 「一键入库」→ 后台自动下载音频或提取图文内容 → 转写成文字 → 向量化（进度实时显示）
4. 右侧对话区直接提问；「导出」可以把已经入库的内容批量导出成 Word/Excel/Markdown/PPT/PDF

> **重置和清理都能在网页上直接操作**：左侧「知识库状态」区域
> —— **「清空入库」**：把向量索引、转写缓存全部清空，所有内容回到"待入库"状态（换了 Embedding 模型之后要用这个重建）；
> —— **「🔄 重置失败/卡住的内容为待入库」**：只把失败或卡住的那部分内容重新处理，其他不受影响。
> （背后对应的接口是 `POST /api/knowledge/clear-all` / `/reset-failed`，一般不需要自己手动调用。）

## 技术栈

| 层级 | 技术 |
|------|------|
| 后端 | FastAPI + SQLAlchemy + SQLite（WAL）+ loguru |
| 向量库 | ChromaDB（cosine，1024 维） |
| LLM | DeepSeek（OpenAI 兼容协议） |
| Embedding | DashScope `qwen3.7-text-embedding`（固定 `dimension=1024`） |
| ASR | DashScope `paraformer-v2`（实时识别接口） |
| 视觉识别 | DashScope `qwen3.7-flash`（图文笔记 OCR / 图表提取） |
| 音频下载 | yt-dlp + ffmpeg（yt-dlp 详情接口失效时浏览器兜底解析） |
| 采集 / 登录 | Playwright + Chromium |
| 导出 | python-docx / openpyxl / python-pptx / reportlab |
| 前端 | React 19 + Vite 6 + TypeScript + Tailwind CSS 3 |

模型可以在 `.env`（启动后会受 DPAPI 保护）里通过 `ASR_MODEL` / `EMBEDDING_MODEL` / `VISION_MODEL` 三个变量切换。
换了 Embedding 模型之后，记得在前端点一下「清空入库」（或调用 `POST /api/knowledge/clear-all`）重建索引，
不然新旧向量对不上，检索结果会不准。

## 项目结构

```
backend/
├─ app/
│  ├─ main.py                     FastAPI 入口 / 生命周期
│  ├─ core/config.py              Pydantic Settings
│  ├─ core/logging.py             loguru + uvicorn 访问日志过滤
│  ├─ api/routes/                 auth / favorites / knowledge / chat / system
│  └─ services/
│     ├─ douyin_collector.py      Playwright 登录 + 收藏夹抓取（抖音）
│     ├─ bilibili/                哔哩哔哩登录 + 收藏夹抓取
│     ├─ zhihu_collector.py       知乎扫码登录 + 收藏夹抓取
│     ├─ douyin_media_resolver.py 浏览器兜底解析媒体地址
│     ├─ media_service.py         yt-dlp 音频下载 + ffmpeg 转码 + 缓存清理
│     ├─ asr_service.py / asr_worker.py   子进程隔离的 DashScope 语音转写
│     ├─ vision_service.py        Qwen-VL 图文视觉提取
│     ├─ text_processing.py       清洗 / 切块 / 标题去引流 tag
│     ├─ chroma_service.py        向量库读写（按平台分集合）
│     ├─ llm_service.py           DeepSeek 对话 + DashScope Embedding
│     ├─ rag_service.py           检索 + 生成
│     ├─ knowledge_service.py     入库流水线编排
│     ├─ media_archive_service.py 原视频归档（yt-dlp）与 LRU 清理
│     ├─ package_export_service.py / package_import_service.py  知识库包导出 / 校验 / 导入
│     ├─ youtube/                 YouTube 页面解析、客户端、正文提取器
│     ├─ worker.py                入库后台队列
│     ├─ export_worker.py         批量导出后台任务
│     └─ batch_export_service.py / markdown_export.py   多格式导出
├─ tests/
└─ pyproject.toml
frontend/
└─ src/
   ├─ App.tsx  api.ts
   ├─ pages/         LandingPage · Workspace
   └─ components/    LoginModal · SourcesPanel · ChatPanel · ExportModal · ...
docs/                              多语言说明文档 (README.{en,ja,fr,de,ko,ru,hi}.md)
launcher.py                        前后端聚合启动器
launcher_i18n.py                   启动器多语言文案
start.bat                          Windows 一键启动
version.txt                        版本号单一来源（release-please 维护）
```

## 主要 API

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/auth/douyin/login/start` | 开始抖音扫码登录 |
| GET | `/api/auth/douyin/login/status` | 查询抖音登录状态 |
| POST | `/api/auth/douyin/logout` | 退出抖音登录 |
| POST | `/api/auth/bilibili/qrcode/generate` | 生成哔哩哔哩登录二维码 |
| GET | `/api/auth/bilibili/qrcode/poll` | 轮询哔哩哔哩二维码状态 |
| GET | `/api/auth/bilibili/status` | 查询哔哩哔哩登录状态 |
| POST | `/api/auth/bilibili/logout` | 退出哔哩哔哩登录 |
| POST | `/api/auth/zhihu/login/start` | 开始知乎扫码登录 |
| GET | `/api/auth/zhihu/login/status` | 查询知乎登录状态 |
| POST | `/api/auth/zhihu/login/cancel` | 取消知乎登录 |
| POST | `/api/auth/zhihu/logout` | 退出知乎登录 |
| POST | `/api/favorites/sync` | 同步收藏夹 |
| GET | `/api/favorites/collections` | 获取收藏夹列表 |
| GET | `/api/favorites/collections/{collection_id}/videos` | 获取收藏内容 |
| POST | `/api/knowledge/sync` | 一键入库 |
| GET | `/api/knowledge/sync/{task_id}` | 查询入库进度 |
| GET | `/api/knowledge/stats` | 知识库统计 |
| POST | `/api/knowledge/clear-all` | 清空知识库 |
| POST | `/api/knowledge/reset-failed` | 重置失败项 |
| POST | `/api/knowledge/export/batch` | 创建批量导出任务 |
| GET | `/api/knowledge/export/batch/{task_id}` | 查询批量导出任务 |
| GET | `/api/knowledge/export/batch/{task_id}/download` | 下载批量导出结果 |
| POST | `/api/system/pick-directory` | 系统原生目录选择框 |
| POST | `/api/auth/youtube/login/start` | 打开浏览器窗口开始 YouTube 登录 |
| GET | `/api/auth/youtube/login/status` | 查询 YouTube 登录状态 |
| POST | `/api/auth/youtube/logout` | 退出 YouTube 登录 |
| POST | `/api/knowledge/archive/{content_item_id}` | 下载并归档原视频（需在设置中开启） |
| GET | `/api/knowledge/archive/stats` | 归档占用与配额 |
| POST | `/api/knowledge/package/export` | 导出 `.akasha` 知识库包 |
| POST | `/api/knowledge/package/validate` | 只读校验知识库包 |
| POST | `/api/knowledge/package/import` | 导入知识库包 |
| GET | `/api/settings/archive` | 读取媒体归档设置与用量 |
| PUT | `/api/settings/archive` | 修改归档开关 / 画质上限 / 配额 |
| POST | `/api/chat/ask` | 发起对话 |
| POST | `/api/chat/ask/stream` | 发起流式对话 |
| GET | `/api/chat/sessions` | 获取对话列表 |
| GET | `/api/chat/sessions/{session_id}/messages?limit=200&before&until` | 获取对话历史（每页最多 200 条） |
| GET | `/api/chat/sessions/{session_id}/snapshot` | 获取用于导出的固定对话边界 |

## 费用说明

| 服务 | 计费 | 说明 |
|------|------|------|
| DeepSeek LLM | 按 Token | 对话与导出 AI 整理，较便宜 |
| DashScope ASR | 按时长 | 有免费额度 |
| DashScope Embedding / 视觉 | 按 Token | 有免费额度 |

## 参与贡献

提交信息请使用[约定式提交](https://www.conventionalcommits.org/zh-hans/)前缀
（`feat:` / `fix:` / `chore:` …），release-please 据此自动生成版本与 Release。
所有改动经 PR 合入 `main`，CI（后端 pytest + 前端构建）需通过。
反馈问题请走 Issue 模板，附上报错截图、`logs/` 日志与运行环境版本。

## License

[MIT](LICENSE)
