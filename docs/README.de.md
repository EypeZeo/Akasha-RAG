<p align="right"><a href="../README.md">简体中文</a> · <a href="README.en.md">English</a> · <a href="README.ja.md">日本語</a> · <a href="README.fr.md">Français</a> · <b>Deutsch</b> · <a href="README.ko.md">한국어</a> · <a href="README.ru.md">Русский</a> · <a href="README.hi.md">हिन्दी</a></p>

# Akasha-RAG · Plattformübergreifende Favoriten-RAG-Wissensdatenbank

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

Fasse Favoriten aus mehreren Plattformen zu einer durchsuchbaren, dialogfähigen persönlichen Wissensdatenbank zusammen.

## Unterstützte Plattformen

| Plattform | Unterstützte Favoriteninhalte |
| :---: | :---: |
| Douyin | Kurzvideos und Bild-Text-Beiträge |
| Bilibili | Videos |
| Zhihu | Videos sowie Text- und Bildinhalte, einschließlich Artikeln und Antworten |
| YouTube | Videos (Später ansehen / gelikte Videos / eigene Playlists; Untertitel zuerst, ohne Untertitel Spracherkennung) |

```mermaid
flowchart LR
    subgraph col["Erfassung"]
        DY[Douyin-Favoriten]
        BILI[Bilibili-Favoriten]
        ZH[Zhihu-Favoriten]
        YT[YouTube]
    end
    DY --> DL[Audio-Download<br/>yt-dlp]
    BILI --> DL
    YT --> CAP[Verfügbare Untertitel]
    CAP --> CHUNK
    YT -.-> DL
    DY --> IMG[Bildnotizen<br/>Qwen-VL Vision]
    ZH --> TEXT[Seitentext<br/>Artikel / Antworten / Videobeschreibungen]
    DL --> ASR[Transkription<br/>DashScope ASR]
    ASR --> CHUNK[Chunking]
    IMG --> CHUNK
    TEXT --> CHUNK
    CHUNK --> EMBED[Embeddings]
    EMBED --> VDB[(ChromaDB)]
    VDB --> CHAT[RAG-Chat]
```

## Schnellstart

### Voraussetzungen
- Windows 10 oder neuer (64-Bit, einschließlich Windows Server 2016 und höher)

> Die Ein-Klick-Installation richtet automatisch alles ein, was du brauchst — Python, Node.js, ffmpeg, die Backend-Umgebung, Frontend-Abhängigkeiten und die Browser-Komponente —, ohne jemals die eigenen Einstellungen deines Rechners zu verändern. Unter Windows 7/8/8.1, Linux oder macOS die „Manuelle Installation" weiter unten verwenden.
> Bei einigen Sonderfällen (Windows Server Core, Windows auf ARM64) können bekannte Kompatibilitätsprobleme auftreten — siehe „Manuelle Installation" weiter unten.

### Installation

**Ein-Klick (empfohlen, nur Windows 10+)**

```powershell
# Einfach start.bat doppelklicken -- beim ersten Start wird alles Nötige automatisch heruntergeladen.
# Der Download-Fortschritt wird angezeigt; einfach abwarten, bis er fertig ist.
```

**Manuelle Installation (andere Systeme / Contributor, die am Code arbeiten wollen)**

```powershell
# Backend
cd backend
pip install uv
uv sync --python 3.12
playwright install chromium
# Hier muss ffmpeg selbst installiert und dem PATH hinzugefügt werden
# (die Ein-Klick-Installation erledigt diesen Schritt automatisch, die manuelle nicht)

# Frontend
cd ../frontend
npm install
```

### Konfiguration

Existiert `backend/.env` beim ersten Start noch nicht, legt der Launcher sie automatisch aus `.env.example` an; danach müssen zwei Keys ausgefüllt werden, bevor der Dienst startet. Der Launcher zeigt ausschließlich an, welcher Variablenname fehlt und wo die Datei liegt — die Key-Werte selbst werden nie ausgegeben.

```powershell
cd backend
# Die automatisch erstellte .env öffnen (oder manuell copy .env.example .env ausführen) und mindestens ausfüllen:
#   DASHSCOPE_API_KEY=dein Alibaba-Cloud-Bailian-API-Key   (Transkription + Embeddings + Bilderkennung)
#   DEEPSEEK_API_KEY=dein DeepSeek-API-Key                  (Chat)
```

Falls dein Netzwerk diese Download-Adressen nicht erreicht, kannst du `AKASHA_RUNTIME_MIRROR=https://ihre-mirror-basis` setzen, um über einen Mirror zu laden; der Mirror ändert nur, woher die Installationsdateien selbst kommen — die Prüfsummen zu ihrer Verifikation stammen immer von der offiziellen Quelle, sodass ein Mirror-Wechsel diese Sicherheitsprüfung nie umgeht.

### Start

```powershell
# Ein Befehl (Backend + Frontend in einem Terminal, Logs werden automatisch gespeichert, Browser öffnet sich sobald bereit)
start.bat
```

Oder getrennt: in `backend` `uv run uvicorn app.main:app --reload --port 8000`;
in `frontend` `npm run dev`; dann http://localhost:5173 öffnen.

> **UI-Sprache**: Der Text im Launcher-Fenster richtet sich nach der Umgebungsvariablen
> `AKASHA_LANG` — eine von `zh` / `en` / `ja` / `fr` / `de` / `ko` / `ru` / `hi`. Ohne
> Wert wird sie automatisch aus deinem System erkannt, mit Rückfall auf Englisch, falls das fehlschlägt.
> Beispiel: `set AKASHA_LANG=de && start.bat`.

## Ablauf

1. „Plattform-Anmeldung" → Douyin, Bilibili, Zhihu oder YouTube auswählen und den angezeigten Anmeldevorgang abschließen (jede Plattform meldet sich unabhängig an)
   (die ersten drei laufen über einen QR-Code; YouTube öffnet ein Browserfenster, in dem du die Google-Anmeldung selbst abschließt — dieses Tool trägt nie deine Zugangsdaten ein)
   Auf der YouTube-Anmeldeseite lässt sich auch eine bestehende Sitzung aus einem lokalen Browser oder einer `cookies.txt`-Datei importieren.
2. „Synchronisieren", um die Favoriten zu laden (erneuter Klick erzwingt eine neue Erfassung und meldet Anzahl der Hinzugefügten/Entfernten)
3. „Einlesen" → das Backend lädt Audio oder extrahiert Bildtext → transkribiert → erzeugt Embeddings (Live-Fortschritt)
4. Fragen im Chat-Panel stellen; „Exportieren" erzeugt Word/Excel/Markdown/PPT/PDF aus den eingelesenen Inhalten

> **Zurücksetzen und Leeren erfolgen beide über die Oberfläche** — Bereich „Status der Wissensdatenbank" links:
> — **„Einlesungen leeren"**: setzt den Vektorindex zurück, leert den Transkriptions-Cache und setzt alles auf „ausstehend"
> (zum Neuaufbau nach einem Wechsel des Embedding-Modells);
> — **„🔄 Fehlgeschlagene/hängende Einträge auf ausstehend zurücksetzen"**: rollt nur fehlgeschlagene oder hängende Einträge zurück, alles andere bleibt unangetastet.
> (Entspricht `POST /api/knowledge/clear-all` / `/reset-failed`; normalerweise nie manuell aufgerufen.)

## Technologie-Stack

| Ebene | Technologie |
|-------|-------------|
| Backend | FastAPI + SQLAlchemy + SQLite (WAL) + loguru |
| Vektorspeicher | ChromaDB (Cosinus, 1024 Dimensionen) |
| LLM | DeepSeek (OpenAI-kompatibel) |
| Embedding | DashScope `qwen3.7-text-embedding` (fest `dimension=1024`) |
| ASR | DashScope `paraformer-v2` (Echtzeit-Erkennungs-API) |
| Vision | DashScope `qwen3.7-flash` (OCR von Bildnotizen / Diagrammextraktion) |
| Audio-Download | yt-dlp + ffmpeg (Browser-Rückfall, wenn die yt-dlp-Detail-API ausfällt) |
| Erfassung / Anmeldung | Playwright + Chromium |
| Export | python-docx / openpyxl / python-pptx / reportlab |
| Frontend | React 19 + Vite 6 + TypeScript + Tailwind CSS 3 |

Modelle sind über `.env` umschaltbar (`ASR_MODEL` / `EMBEDDING_MODEL` / `VISION_MODEL`).
Nach dem Ändern von `EMBEDDING_MODEL` mit der Frontend-Schaltfläche „Einlesungen leeren"
(oder `POST /api/knowledge/clear-all`) neu aufbauen — sonst liegen alte und neue Vektoren in inkonsistenten semantischen Räumen und die Suchergebnisse verschlechtern sich.

## Struktur

```
backend/
├─ app/
│  ├─ main.py                     FastAPI-Einstieg / Lifespan
│  ├─ core/config.py              Pydantic Settings
│  ├─ core/logging.py             loguru + uvicorn Access-Log-Filter
│  ├─ api/routes/                 auth / favorites / knowledge / chat / system
│  └─ services/
│     ├─ douyin_collector.py      Playwright-Anmeldung + Favoriten-Scrape (Douyin)
│     ├─ bilibili/                Bilibili-Anmeldung + Favoriten-Scrape
│     ├─ zhihu_collector.py       Zhihu-QR-Anmeldung + Favoriten-Scrape
│     ├─ douyin_media_resolver.py Browser-Rückfall zur Medienauflösung
│     ├─ media_service.py         yt-dlp-Download + ffmpeg-Transcode + Cache-Bereinigung
│     ├─ asr_service.py / asr_worker.py   subprozess-isolierte DashScope-ASR
│     ├─ vision_service.py        Qwen-VL-Bildextraktion
│     ├─ text_processing.py       Bereinigung / Chunking / Entfernen von Titel-Hashtags
│     ├─ chroma_service.py        Vektorspeicher-I/O (eine Collection pro Plattform)
│     ├─ llm_service.py           DeepSeek-Chat + DashScope-Embeddings
│     ├─ rag_service.py           Retrieval + Generierung
│     ├─ knowledge_service.py     Orchestrierung der Einlese-Pipeline
│     ├─ media_archive_service.py Archivierung der Originalvideos (yt-dlp) + LRU-Bereinigung
│     ├─ package_export_service.py / package_import_service.py   Export / Prüfung / Import von Wissensdatenbank-Paketen
│     ├─ youtube/                 YouTube-Seitenanalyse, Client, Inhaltsextraktor
│     ├─ worker.py                Hintergrund-Queue für die Einlesung
│     ├─ export_worker.py         Hintergrund-Task für Batch-Export
│     └─ batch_export_service.py / markdown_export.py   Multi-Format-Export
├─ tests/
└─ pyproject.toml
frontend/
└─ src/
   ├─ App.tsx  api.ts
   ├─ pages/         LandingPage · Workspace
   └─ components/    LoginModal · SourcesPanel · ChatPanel · ExportModal · ...
docs/                              multilingual documentation (README.{en,ja,fr,de,ko,ru,hi}.md)
launcher.py                        vereinter Backend-+-Frontend-Launcher
launcher_i18n.py                   mehrsprachige Launcher-Texte
start.bat                          Windows-Ein-Klick-Start
version.txt                        einzige Quelle der Version (von release-please gepflegt)
```

## Wichtige APIs

| Methode | Pfad | Zweck |
|---------|------|-------|
| POST | `/api/auth/douyin/login/start` | Douyin-QR-Anmeldung starten |
| GET | `/api/auth/douyin/login/status` | Douyin-Anmeldestatus abrufen |
| POST | `/api/auth/douyin/logout` | Von Douyin abmelden |
| POST | `/api/auth/bilibili/qrcode/generate` | Bilibili-Anmelde-QR erzeugen |
| GET | `/api/auth/bilibili/qrcode/poll` | Bilibili-QR-Status abfragen |
| GET | `/api/auth/bilibili/status` | Bilibili-Anmeldestatus abrufen |
| POST | `/api/auth/bilibili/logout` | Von Bilibili abmelden |
| POST | `/api/auth/zhihu/login/start` | Zhihu-QR-Anmeldung starten |
| GET | `/api/auth/zhihu/login/status` | Zhihu-Anmeldestatus abrufen |
| POST | `/api/auth/zhihu/login/cancel` | Zhihu-Anmeldung abbrechen |
| POST | `/api/auth/zhihu/logout` | Von Zhihu abmelden |
| POST | `/api/favorites/sync` | Favoriten synchronisieren |
| GET | `/api/favorites/collections` | Favoritenordner auflisten |
| GET | `/api/favorites/collections/{collection_id}/videos` | Ordnerinhalt abrufen |
| POST | `/api/knowledge/sync` | Einlesen starten |
| GET | `/api/knowledge/sync/{task_id}` | Einlesefortschritt abrufen |
| GET | `/api/knowledge/stats` | Wissensdatenbankstatistik abrufen |
| POST | `/api/knowledge/clear-all` | Wissensdatenbank leeren |
| POST | `/api/knowledge/reset-failed` | Fehlgeschlagene Einträge zurücksetzen |
| POST | `/api/knowledge/export/batch` | Batch-Export erstellen |
| GET | `/api/knowledge/export/batch/{task_id}` | Batch-Exportstatus abrufen |
| GET | `/api/knowledge/export/batch/{task_id}/download` | Batch-Export herunterladen |
| POST | `/api/system/pick-directory` | Nativer Ordner-Auswahldialog |
| POST | `/api/auth/youtube/login/start` | Browserfenster öffnen und YouTube-Anmeldung starten |
| GET | `/api/auth/youtube/login/status` | YouTube-Anmeldestatus abrufen |
| POST | `/api/auth/youtube/logout` | Von YouTube abmelden |
| POST | `/api/knowledge/archive/{content_item_id}` | Originalvideo herunterladen und archivieren (muss in den Einstellungen aktiviert sein) |
| GET | `/api/knowledge/archive/stats` | Belegter Archivspeicher und Kontingent |
| POST | `/api/knowledge/package/export` | Ein `.akasha`-Wissensdatenbank-Paket exportieren |
| POST | `/api/knowledge/package/validate` | Ein Paket schreibgeschützt prüfen |
| POST | `/api/knowledge/package/import` | Ein Wissensdatenbank-Paket importieren |
| GET | `/api/settings/archive` | Medienarchiv-Einstellungen und Nutzung lesen |
| PUT | `/api/settings/archive` | Archiv-Schalter / Qualitätsgrenze / Kontingent ändern |
| POST | `/api/chat/ask` | Frage stellen |
| POST | `/api/chat/ask/stream` | Streaming-Frage stellen |
| GET | `/api/chat/sessions` | Chat-Sitzungen auflisten |
| GET | `/api/chat/sessions/{session_id}/messages?limit=200&before&until` | Chat-Verlauf abrufen (höchstens 200 Nachrichten pro Seite) |
| GET | `/api/chat/sessions/{session_id}/snapshot` | Feste Chat-Grenze für den Export abrufen |

## Kosten

| Dienst | Abrechnung | Hinweise |
|--------|------------|----------|
| DeepSeek LLM | pro Token | Chat + KI-Zusammenfassungen beim Export; günstig |
| DashScope ASR | pro Minute | mit Gratis-Kontingent |
| DashScope Embedding / Vision | pro Token | mit Gratis-Kontingent |

## Mitwirken

Verwende die [Conventional Commits](https://www.conventionalcommits.org/de/)-Präfixe
(`feat:` / `fix:` / `chore:` …); release-please leitet daraus Versionen und Releases ab.
Alle Änderungen landen per PR auf `main` und müssen die CI bestehen (Backend-pytest + Frontend-Build).
Für Fehlerberichte bitte die Issue-Vorlage nutzen und einen Fehler-Screenshot, die `logs/`-Ausgabe
und deine Umgebungsversionen anhängen.

## Lizenz

[MIT](../LICENSE)
