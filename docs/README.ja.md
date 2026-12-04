<p align="right"><a href="../README.md">简体中文</a> · <a href="README.en.md">English</a> · <b>日本語</b> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.ko.md">한국어</a> · <a href="README.ru.md">Русский</a> · <a href="README.hi.md">हिन्दी</a></p>

# Akasha-RAG · マルチプラットフォームお気に入り RAG 知識ベース

[![CI](https://github.com/EypeZeo/Akasha-RAG/actions/workflows/ci.yml/badge.svg)](https://github.com/EypeZeo/Akasha-RAG/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/EypeZeo/Akasha-RAG)](https://github.com/EypeZeo/Akasha-RAG/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](../LICENSE)

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Vite](https://img.shields.io/badge/Vite-6-646CFF?logo=vite&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-3-06B6D4?logo=tailwindcss&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![ChromaDB](https://img.shields.io/badge/ChromaDB-FF6B6B?logo=chromatic&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-2EAD33?logo=playwright&logoColor=white)

複数プラットフォームのお気に入りを集約し、検索・対話できる個人ナレッジベースに変えます。

## 対応プラットフォーム

| プラットフォーム | 対応するお気に入りコンテンツ |
| :---: | :---: |
| Douyin | 短編動画、画像・テキスト投稿 |
| 哔哩哔哩 | 動画 |
| Zhihu | 動画、記事や回答などのテキスト・画像コンテンツ |
| YouTube | 動画（後で見る / 高評価した動画 / 自作プレイリスト。字幕を優先し、字幕が無ければ音声文字起こし） |

```mermaid
flowchart LR
    subgraph col["収集"]
        DY[Douyin お気に入り]
        BILI[哔哩哔哩 お気に入り]
        ZH[Zhihu お気に入り]
        YT[YouTube]
    end
    DY --> DL[音声ダウンロード<br/>yt-dlp]
    BILI --> DL
    YT --> CAP[利用可能な字幕]
    CAP --> CHUNK
    YT -.-> DL
    DY --> IMG[画像ノート<br/>Qwen-VL 視覚抽出]
    ZH --> TEXT[ページ本文<br/>記事 / 回答 / 動画説明]
    DL --> ASR[文字起こし<br/>DashScope ASR]
    ASR --> CHUNK[チャンク分割]
    IMG --> CHUNK
    TEXT --> CHUNK
    CHUNK --> EMBED[埋め込み]
    EMBED --> VDB[(ChromaDB)]
    VDB --> CHAT[RAG 対話]
```

## クイックスタート

### 前提条件
- Windows 10 以降（64 ビット、Windows Server 2016 以降を含む）

> ワンクリックインストーラーは、Python、Node.js、ffmpeg、バックエンド環境、フロントエンド依存関係、ブラウザコンポーネントまで、必要なものをすべて自動で用意します。あなたのパソコン自体の設定には一切手を加えません。Windows 7/8/8.1、Linux、macOS の場合は下記の「手動インストール」を使ってください。
> ごく一部の環境（Windows Server Core、ARM64 版 Windows）では、既知の互換性の問題が発生することがあります。詳しくは下記の「手動インストール」を参照してください。

### インストール

**ワンクリック（推奨、Windows 10+ のみ）**

```powershell
# start.bat をダブルクリックするだけで OK。初回はダウンロードが自動で走ります。
# ダウンロードの進捗が表示されるので、終わるまで待ってください。
```

**手動インストール（他の OS を使っている方 / コードを触りたい開発者向け）**

```powershell
# バックエンド
cd backend
pip install uv
uv sync --python 3.12
playwright install chromium
# ここでは ffmpeg を自分でインストールして PATH に追加する必要があります
# （ワンクリック版はこの手順を自動でやってくれますが、手動インストールではやってくれません）

# フロントエンド
cd ../frontend
npm install
```

### 設定

初回起動時に `backend/.env` がまだ無ければ、ランチャーが `.env.example` から自動的に作成します。ただしサービスを起動するには、この後 2 つのキーを入力する必要があります。ランチャーは「どの変数名が足りないか」「ファイルがどこにあるか」だけを表示し、キーの値そのものを出力することはありません。

```powershell
cd backend
# 自動作成された .env を開いて（または自分で copy .env.example .env を実行して）、最低限以下を入力:
#   DASHSCOPE_API_KEY=アリババクラウド百煉の API キー   （文字起こし + 埋め込み + 画像認識）
#   DEEPSEEK_API_KEY=DeepSeek の API キー               （対話）
```

ダウンロード先に直接アクセスできないネットワーク環境では、`AKASHA_RUNTIME_MIRROR=https://ミラーのルート URL` を設定すればミラー経由でダウンロードできます。ミラーが変わるのはインストーラー本体のファイルの取得元だけで、それを検証するためのチェックサムは常に公式ホストから取得されるので、ミラーに切り替えてもこの安全確認が省略されることはありません。

### 起動

```powershell
# ワンコマンド（バックエンド+フロントを 1 ターミナルで並行起動、ログは自動保存、準備が整うとブラウザが自動で開きます）
start.bat
```

個別に起動する場合: `backend` で `uv run uvicorn app.main:app --reload --port 8000`、
`frontend` で `npm run dev`、その後 http://localhost:5173 を開きます。

> **UI 言語**: ランチャーウィンドウの表示言語は環境変数 `AKASHA_LANG` で切り替えられます
> （`zh` / `en` / `ja` / `fr` / `de` / `ko` / `ru` / `hi`）。未設定の場合はシステムの言語から自動判定し、
> 判定できなければ英語にフォールバックします。例: `set AKASHA_LANG=ja && start.bat`。

## 使い方

1. 「プラットフォームログイン」→ Douyin、哔哩哔哩、Zhihu、または YouTube を選び、案内に従ってログイン（各プラットフォームは個別にログインします）
   （前の 3 つは QR コードです。YouTube はブラウザウィンドウが開くので、その中で Google ログインをご自身で完了してください——本ツールがアカウントやパスワードを代理入力することはありません）
   YouTube のログイン画面では、ローカルのブラウザーや `cookies.txt` ファイルからログイン状態を取り込むこともできます。
2. 「同期」でお気に入りを取得（同期済みでも再クリックすると強制的に再取得し、追加/削除件数を表示）
3. 「取り込み」→ バックエンドが音声取得または画像テキスト抽出 → 文字起こし → 埋め込み（進捗をリアルタイム表示）
4. 右側の対話パネルで質問。「エクスポート」で取り込み済みの内容を Word/Excel/Markdown/PPT/PDF 出力

> **リセットとクリアはどちらも UI から実行できます** —— 左側の「ナレッジベース状態」エリア:
> —— **「取り込みをクリア」**: ベクトルインデックスをリセットし、文字起こしキャッシュを消去して、すべてを未取り込みに戻します
> （Embedding モデルを変更したあとの再構築に使用）;
> —— **「🔄 失敗/停止した項目を未取り込みに戻す」**: 失敗・停止したエントリだけを元に戻し、それ以外はそのままにします。
> （それぞれ `POST /api/knowledge/clear-all` / `/reset-failed` に対応。通常は手動で呼ぶ必要はありません。）

## 技術スタック

| レイヤー | 技術 |
|----------|------|
| バックエンド | FastAPI + SQLAlchemy + SQLite (WAL) + loguru |
| ベクトルストア | ChromaDB（cosine、1024 次元） |
| LLM | DeepSeek（OpenAI 互換） |
| Embedding | DashScope `qwen3.7-text-embedding`（`dimension=1024` 固定） |
| ASR | DashScope `paraformer-v2`（リアルタイム認識 API） |
| 画像認識 | DashScope `qwen3.7-flash`（画像ノートの OCR / 図表抽出） |
| 音声取得 | yt-dlp + ffmpeg（yt-dlp の詳細 API 失敗時はブラウザでフォールバック解決） |
| 収集 / ログイン | Playwright + Chromium |
| エクスポート | python-docx / openpyxl / python-pptx / reportlab |
| フロントエンド | React 19 + Vite 6 + TypeScript + Tailwind CSS 3 |

モデルは `.env`（`ASR_MODEL` / `EMBEDDING_MODEL` / `VISION_MODEL`）で切り替え可能です。
`EMBEDDING_MODEL` を変更したらフロントの「取り込みをクリア」ボタン（または
`POST /api/knowledge/clear-all`）で再構築してください。そうしないと新旧のベクトルが異なる意味空間に混在し、検索精度が落ちます。

## ディレクトリ構成

```
backend/
├─ app/
│  ├─ main.py                     FastAPI エントリ / lifespan
│  ├─ core/config.py              Pydantic Settings
│  ├─ core/logging.py             loguru + uvicorn アクセスログのフィルタ
│  ├─ api/routes/                 auth / favorites / knowledge / chat / system
│  └─ services/
│     ├─ douyin_collector.py      Playwright ログイン + お気に入り取得（Douyin）
│     ├─ bilibili/                哔哩哔哩のログイン + お気に入り取得
│     ├─ zhihu_collector.py       Zhihu QR ログイン + お気に入り取得
│     ├─ douyin_media_resolver.py ブラウザでのフォールバック解決
│     ├─ media_service.py         yt-dlp ダウンロード + ffmpeg 変換 + キャッシュ整理
│     ├─ asr_service.py / asr_worker.py   サブプロセス分離の DashScope ASR
│     ├─ vision_service.py        Qwen-VL 画像抽出
│     ├─ text_processing.py       整形 / チャンク分割 / タイトルのハッシュタグ除去
│     ├─ chroma_service.py        ベクトルストア I/O（プラットフォームごとにコレクションを分離）
│     ├─ llm_service.py           DeepSeek 対話 + DashScope 埋め込み
│     ├─ rag_service.py           検索 + 生成
│     ├─ knowledge_service.py     取り込みパイプラインの制御
│     ├─ media_archive_service.py 元動画のアーカイブ（yt-dlp）と LRU クリーンアップ
│     ├─ package_export_service.py / package_import_service.py  ナレッジベースパッケージのエクスポート / 検証 / インポート
│     ├─ youtube/                 YouTube のページ解析、クライアント、本文抽出
│     ├─ worker.py                取り込みのバックグラウンドキュー
│     ├─ export_worker.py         一括エクスポートのバックグラウンドタスク
│     └─ batch_export_service.py / markdown_export.py   マルチフォーマット出力
├─ tests/
└─ pyproject.toml
frontend/
└─ src/
   ├─ App.tsx  api.ts
   ├─ pages/         LandingPage · Workspace
   └─ components/    LoginModal · SourcesPanel · ChatPanel · ExportModal · ...
docs/                              multilingual documentation (README.{en,ja,fr,de,ko,ru,hi}.md)
launcher.py                        バックエンド + フロントの統合ランチャー
launcher_i18n.py                   ランチャーの多言語文言
start.bat                          Windows ワンクリック起動
version.txt                        バージョンの単一ソース（release-please が管理）
```

## 主な API

| メソッド | パス | 用途 |
|----------|------|------|
| POST | `/api/auth/douyin/login/start` | Douyin QR ログインを開始 |
| GET | `/api/auth/douyin/login/status` | Douyin ログイン状態を取得 |
| POST | `/api/auth/douyin/logout` | Douyin からログアウト |
| POST | `/api/auth/bilibili/qrcode/generate` | 哔哩哔哩のログイン QR を生成 |
| GET | `/api/auth/bilibili/qrcode/poll` | 哔哩哔哩 QR の状態を取得 |
| GET | `/api/auth/bilibili/status` | 哔哩哔哩ログイン状態を取得 |
| POST | `/api/auth/bilibili/logout` | 哔哩哔哩からログアウト |
| POST | `/api/auth/zhihu/login/start` | Zhihu QR ログインを開始 |
| GET | `/api/auth/zhihu/login/status` | Zhihu ログイン状態を取得 |
| POST | `/api/auth/zhihu/login/cancel` | Zhihu ログインをキャンセル |
| POST | `/api/auth/zhihu/logout` | Zhihu からログアウト |
| POST | `/api/favorites/sync` | お気に入りを同期 |
| GET | `/api/favorites/collections` | お気に入りフォルダ一覧を取得 |
| GET | `/api/favorites/collections/{collection_id}/videos` | フォルダのコンテンツを取得 |
| POST | `/api/knowledge/sync` | 登録を開始 |
| GET | `/api/knowledge/sync/{task_id}` | 登録の進捗を取得 |
| GET | `/api/knowledge/stats` | ナレッジベース統計を取得 |
| POST | `/api/knowledge/clear-all` | ナレッジベースを消去 |
| POST | `/api/knowledge/reset-failed` | 失敗項目をリセット |
| POST | `/api/knowledge/export/batch` | 一括エクスポートを作成 |
| GET | `/api/knowledge/export/batch/{task_id}` | 一括エクスポート状態を取得 |
| GET | `/api/knowledge/export/batch/{task_id}/download` | 一括エクスポートをダウンロード |
| POST | `/api/system/pick-directory` | OS ネイティブのフォルダ選択 |
| POST | `/api/auth/youtube/login/start` | ブラウザウィンドウを開いて YouTube ログインを開始 |
| GET | `/api/auth/youtube/login/status` | YouTube ログイン状態を取得 |
| POST | `/api/auth/youtube/logout` | YouTube からログアウト |
| POST | `/api/knowledge/archive/{content_item_id}` | 元の動画をダウンロードしてアーカイブ（設定で有効にする必要あり） |
| GET | `/api/knowledge/archive/stats` | アーカイブの使用量とクォータ |
| POST | `/api/knowledge/package/export` | `.akasha` ナレッジベースパッケージをエクスポート |
| POST | `/api/knowledge/package/validate` | 読み取り専用でパッケージを検証 |
| POST | `/api/knowledge/package/import` | ナレッジベースパッケージをインポート |
| GET | `/api/settings/archive` | メディアアーカイブ設定と使用量を取得 |
| PUT | `/api/settings/archive` | アーカイブのオン/オフ・画質上限・クォータを変更 |
| POST | `/api/chat/ask` | 対話を開始 |
| POST | `/api/chat/ask/stream` | ストリーミング対話を開始 |
| GET | `/api/chat/sessions` | 対話一覧を取得 |
| GET | `/api/chat/sessions/{session_id}/messages?limit=200&before&until` | 対話履歴を取得（1 ページ最大 200 件） |
| GET | `/api/chat/sessions/{session_id}/snapshot` | エクスポート用の固定対話境界を取得 |

## コスト

| サービス | 課金 | 備考 |
|----------|------|------|
| DeepSeek LLM | トークン単位 | 対話とエクスポートの AI 整理。安価 |
| DashScope ASR | 時間単位 | 無料枠あり |
| DashScope Embedding / 画像 | トークン単位 | 無料枠あり |

## コントリビュート

コミットメッセージは [Conventional Commits](https://www.conventionalcommits.org/ja/)
のプレフィックス（`feat:` / `fix:` / `chore:` …）を使用してください。
release-please がそれをもとにバージョンと Release を自動生成します。
変更はすべて PR 経由で `main` に入り、CI（バックエンド pytest + フロントエンドビルド）の通過が必要です。
不具合報告は Issue テンプレートを使い、エラースクリーンショット・`logs/` のログ・実行環境のバージョンを添付してください。

## ライセンス

[MIT](../LICENSE)
