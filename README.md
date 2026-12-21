# Amigo Voice Assistant 🎙️✨

A private, intelligent, and agentic personal desktop assistant for Windows powered locally by **Ternary Bonsai 2 9B** (via **PrismML `llama-server`**), **Faster-Whisper** offline neural speech recognition, **Supertonic 3** (44.1 kHz, 31-language ONNX) neural speech synthesis, and **Memvid + Tantivy** local memory/RAG.

Amigo provides desktop automation, browser & window control, document intelligence (invoices, PDFs, spreadsheets, slides), live interactive action cards (countdown timers, reminders & untimed tasks, weather telemetry, stock/crypto quotes, media), deep web search, screen vision, app management, and an adaptive local memory system—running its core reasoning, tool calling, OCR, memory, and speech locally with **zero cloud LLM API keys required**.

![Amigo Dashboard](amigo_screenshot.png)

---

## 🚀 What's New

### 🧠 **Schema-Driven Agentic Reasoning & Unified Dialogue Engine**
- **Structured tool calling** via **Ternary Bonsai 2 9B** on local **PrismML `llama-server`** across **14 orthogonal core tools** (zero regex/keyword intent routing—see [AMIGO_RULES.md](AMIGO_RULES.md))
- **Unified `dialogue.py` contract** (`ToolResult`) grounding every reply in real structured tool outputs, with multilingual and code-switching responses matching the user's language and style
- **Multi-step ReAct observe-act loops** — chains compound requests across tools with deduplication and KV-cache slot reuse
- **Safety confirmations (`pending_confirmation`)** — sensitive OS/power actions ask for explicit approval before executing
- **Configurable long-form generation** — raised, env-configurable token defaults (`AMIGO_TEXT_MAX_TOKENS=3072`, `AMIGO_STREAM_MAX_TOKENS=2048`, `AMIGO_THINKING_MAX_TOKENS=3072`, `AMIGO_AGENT_MAX_TOKENS=2048`)
- **Internal reasoning toggle** — enable or disable `<think>...</think>` reasoning on the fly

### ✅ **Unified Reminders, Timers & Untimed Tasks**
- **Untimed tasks / to-dos** — omit `time` when creating an item to save a checklist task with no alarm
- **Completion & priority tracking** — mark items done/reopened by voice or UI, with optional `low` / `medium` / `high` priority
- **Persisted checklist cards** — `ActionCardDeck` syncs completion toggles directly with `POST /api/reminders/<id>/toggle`
- **Morning briefings** — surfaces today's timed reminders, **open untimed tasks**, weather, battery, and optional calendar events

### 🔍 **Proactive Intelligence Engine**
- **Background monitoring** — battery alerts, focus-break wellness check-ins, weather & optional calendar checks
- **Adaptive routine tracking** — records day/hour action patterns and learns from acknowledgement/dismissal feedback
- **Quiet hours & cooldowns** — non-intrusive configurable limits so casual suggestions never spam you
- **Focus sessions** — tracked goal & duration state via `schedule(action="focus_mode")`

### 📁 **Enhanced Memvid RAG & Document Intelligence**
- **Single-file serverless memory capsule** (`memvid-sdk` + Tantivy retrieval)
- **Conversation timeline & fact CRUD** — browse turns by range (`oldest`/`newest`), semantic search, remember/forget personal facts, and manage memories via `/api/memories`
- **Background incremental indexer** — low-priority periodic crawling & indexing of local documents (`.pdf`, `.docx`, `.pptx`, `.xlsx`, text)
- **File upload & instant analysis** — drag-and-drop PDFs or images for immediate Q&A and summarization

### 🌐 **Global System-Wide Hotkey (`Alt+V`)**
- **Wake Amigo anywhere on Windows** — works from VS Code, browsers, Word, games, or any active app
- **Foreground window context capture** — captures active window context for context-aware commands
- **Headless friendly** — works even without keeping the dashboard browser tab open

### 🎨 **Modern React 19 Dashboard**
- **4 curated kinetic typography styles** — Silk Emerge (`silk_blur`), Liquid Glide (`fluid_glide`), Specular Sheen (`ambient_shimmer`), Serene Float (`calm_breathe`)
- **6 thinking orb styles** — `globe`, `orbits`, `web`, `morph`, `ring`, `rubik` (`@yogesharc/thinking-orbs`)
- **8 curated color themes** — `beams`, `violet`, `cobalt`, `emerald`, `sunset`, `cyan`, `weather`, `noir`
- **Flexible window modes** — `floating`, `docked_right`, `docked_bottom`, `fullscreen`
- **Interactive action cards** — live timers, persisted reminder/task checklists, weather telemetry, stock/crypto quotes, and media controls
- **Real-time SSE event streaming** — live assistant state, media track updates, reminders/timers, and RAG indexing progress
- **Settings & Voice controls** — model switching, thinking mode, voice selection, auto-speech toggle, memory settings, and proactive config

### 🔧 **System, Web & Optional Productivity Integrations**
- **Windows automation & settings engine** — launch/close apps, window management, keyboard shortcuts, volume, brightness, power controls, recycle bin, and OS settings get/change/toggle
- **Multi-provider live web search** — Bing RSS, DuckDuckGo Lite/DDGS, Google News RSS, and Wikipedia with readability extraction, image search, live stock/crypto quotes, and YouTube resolution
- **Content generation & delivery** — draft, regenerate, revert, paste/type into target apps, or copy to clipboard while preserving existing clipboard contents
- **Screen & image vision** — GDI capture, native Windows Media OCR (`winocr`), UI tree fusion, and optional multimodal image analysis
- **Optional Outlook email & calendar** — read unread emails, search emails, draft replies (never auto-sends), and view calendar events *(disabled by default; enable via `AMIGO_ENABLE_OUTLOOK_MAIL=1` / `AMIGO_ENABLE_OUTLOOK_CALENDAR=1`)*

---

## 🛠️ Tech Stack

| Layer | Technology |
|---|---|
| **Local LLM Engine** | PrismML `llama-server` serving **Ternary Bonsai 2 9B** (GGUF, PQ2_0 / MTP), auto-detecting CUDA 12, Metal, Vulkan, or CPU with KV-cache slot reuse |
| **Agent & Dialogue** | Bounded ReAct multi-step tool calling across **14 core OpenAI-style schemas** + unified `dialogue.py` structured `ToolResult` response synthesis |
| **Speech-to-Text (STT)** | `faster-whisper` (CTranslate2 + Silero VAD) offline transcription with `SpeechRecognition` support |
| **Text-to-Speech (TTS)** | `supertonic` (**Supertonic 3**) 44.1 kHz, 31-language ONNX neural speech synthesis with adaptive chunking & `sounddevice` playback |
| **Memory & Local RAG** | `memvid-sdk` single-file memory capsule + Tantivy search, background folder indexing (`pypdf`, `pdfplumber`, `python-docx`, `python-pptx`, `openpyxl`) |
| **Screen Vision & OCR** | Native Windows Media OCR (`winocr`), UI tree fusion, and optional multimodal image analysis (`Pillow`) |
| **OS Automation** | `pywin32`, `pycaw`, `screen-brightness-control`, `pyautogui`, `psutil`, native Win32 app discovery & shell control |
| **Web Search & Data** | Multi-provider async search (Bing RSS, DuckDuckGo Lite/DDGS, Google News RSS, Wikipedia) with readability extraction, image search, stock/crypto quotes, and YouTube resolution |
| **Backend Server** | Flask 3 REST API + real-time Server-Sent Events (`/events`) + global `Alt+V` hotkey service |
| **Frontend UI** | React 19, TypeScript 5.8, Vite 6, Tailwind CSS 4, Framer Motion, `@yogesharc/thinking-orbs`, `lucide-react`, `@hugeicons/react` |

---

## 🌟 Key Capabilities & Features

- **100% Local Core AI** — Powered by **Ternary Bonsai 2 9B** via bundled **PrismML `llama-server`** with CUDA 12 GPU acceleration (auto-falling back to Metal, Vulkan, or CPU).
- **Schema-Driven Tool Agent** — The LLM reasons over conversation context, active runtime state, and 14 clean JSON tool schemas—no brittle regexes or keyword lists.
- **Multi-Step Compound Command Chains** — Execute complex commands like *"Open Notepad and type Hello World"* or *"Check weather in Tokyo and set a 10 minute timer"* in one turn.
- **Desktop & Windows Automation** — Launch or close installed desktop apps, manage windows (`minimize_all`, `maximize`, `restore`, `switch_window`), send keyboard shortcuts (`press_key`), adjust volume/brightness, toggle Windows settings, and control power states safely with confirmation.
- **Browser & Web Control** — Open URLs/domains, search and play requested songs/videos on YouTube, search the live web with optional full-page readability extraction, fetch images, and look up stock/crypto quotes.
- **Offline Speech-to-Text (STT)** — `faster-whisper` (CTranslate2 + Silero VAD) for accurate multilingual offline transcription, plus `SpeechRecognition` support.
- **44.1 kHz Studio Neural TTS** — `Supertonic 3` delivers fast ONNX speech synthesis across 31 languages with adaptive chunking, runtime speed tuning, and phonetic cleanup (`num2words`).
- **Curated Kinetic Typography** — 4 fluid animation styles:
  - **Silk Emerge (`silk_blur`)** — Optical blur dissipation & gentle vertical drift.
  - **Liquid Glide (`fluid_glide`)** — Smooth, critically damped spring upward glide.
  - **Specular Sheen (`ambient_shimmer`)** — Refined metallic light sheen sweep across text.
  - **Serene Float (`calm_breathe`)** — Subtle low-amplitude float for calm focus.
- **RAG Document Intelligence & Q&A** — Query or summarize local `.pdf`, `.docx`, `.xlsx`, `.pptx`, and text files with grounded evidence retrieval.
- **Interactive Action Cards & Widgets**:
  - **Live Countdown Timers** — Circular progress ring, live remaining duration, and desktop toast notifications.
  - **Reminders & Untimed Task Checklist** — Persisted completion ring, hide/show completed toggle, priority badges (`low`/`medium`/`high`), and formatted due times.
  - **Weather Telemetry** — Dynamic live conditions, temperature, humidity, wind, and forecast data.
  - **Stock & Crypto Quotes** — Structured live market cards.
  - **Media Controls** — Current playing track info and playback controls.
- **Intent Bridge HUD** — Live pill HUD displaying active tool execution status.
- **Global Wake Hotkey (`Alt+V`)** — Trigger voice commands from any Windows application with active window context.
- **Intelligent Screen & Image Vision** — GDI capture + native Windows OCR (`winocr`) + UI tree fusion + optional multimodal Q&A.
- **Draft & Clipboard Delivery** — Write, regenerate, revert, paste/type directly into apps (preserving clipboard), or copy deliverables to the clipboard.

---

## 🧠 Neural Agent Architecture

Amigo uses a unified, schema-driven pipeline powered by **PrismML `llama-server`**, `tool_registry.py`, and `dialogue.py`:

```text
User Voice / Text Input (Dashboard, CLI, or Alt+V Hotkey)
                          │
                          ▼
  ┌────────────────────────────────────────────────────────┐
  │        dialogue.process_turn() (Unified Lifecycle)      │
  └────────────────────────────────────────────────────────┘
                          │
                          ▼
  ┌────────────────────────────────────────────────────────┐
  │      tool_registry.run_agent_turn() (ReAct Loop)        │
  │  • Static KV-cache-friendly 14 core OpenAI tool schemas │
  │  • Active runtime context (timers, tasks, facts, screen)│
  │  • Multi-step observe → act execution with dedup guard  │
  │  • Safety gate via pending_confirmation for risky ops   │
  └────────────────────────────────────────────────────────┘
                          │
            ┌─────────────┴─────────────┐
            ▼                           ▼
  ┌───────────────────┐       ┌────────────────────────┐
  │  Tool Execution   │       │  Direct Chat / Writing │
  │  (Structured      │       │  (Up to AMIGO_TEXT_    │
  │   ToolResult)     │       │   MAX_TOKENS = 3072)   │
  └───────────────────┘       └────────────────────────┘
            │                           │
            └─────────────┬─────────────┘
                          ▼
  ┌────────────────────────────────────────────────────────┐
  │         dialogue.generate_reply() (Single Voice)        │
  │  • Grounded strictly in structured ToolResult payloads  │
  │  • Matches user's language & code-switching style       │
  │  • Emits ActionCard metadata + SSE events + TTS speech  │
  └────────────────────────────────────────────────────────┘
```

### 14 Core Tools (`amigo/utils/tool_registry.py`)

| Tool | Capabilities |
|---|---|
| `app_control` | Launch/close installed Windows desktop apps, manage windows (`minimize_all`, `maximize`, `restore`, `switch_window`), or send keyboard shortcuts (`press_key`) |
| `text_delivery` | Write, paste, type, or copy deliverables (emails, code, notes, rewrites) into an app or clipboard; read clipboard; fetch/revert saved drafts |
| `local_files` | Find files on disk, open/reveal files, copy file paths, or open folders in File Explorer |
| `document_qa` | Search and answer questions from indexed local documents, or summarize a local document |
| `web_search` | Live web search (with optional full-page readability extraction), image search, and live stock/crypto quotes |
| `browser` | Open a URL/domain in the browser, or search and play a requested song or video on YouTube |
| `media` | Control already-playing OS media (`resume`, `pause`, `next`, `previous`), check current track, or stop speaking |
| `system` | Volume, brightness, Windows settings get/change/toggle, hardware status, power state, recycle bin, history panel, or exit |
| `screen` | Read visible text and UI tree contents on screen (and answer questions), or capture a screenshot |
| `schedule` | Countdown timers, scheduled reminders, **untimed tasks/to-dos** (omit `time`), optional `priority` (`low`/`medium`/`high`), `complete`/reopen, snooze, cancel, focus mode, and morning briefings |
| `mail_calendar` | Read/search/unread emails, draft emails (Outlook or Gmail compose, never auto-sends), and view/search calendar events *(Outlook COM disabled by default)* |
| `info` | Current clock time (optional IANA timezone), date, and live weather |
| `memory` | Inspect Memvid conversation timeline (`oldest`/`newest`, turn ranges), semantic search, and manage personal facts (`list_facts`, `remember`, `forget`) |
| `pending_confirmation` | Approve or cancel a pending sensitive action when awaiting confirmation |

---

## 🧠 RAG & Adaptive Memory Architecture

Amigo uses a single-file local memory layer powered by **Memvid** and **Tantivy**:

### Memory Collections & Search
| Collection | Purpose |
|---|---|
| `conversations` | Past conversation turns searchable by semantics or positional timeline (`start_turn` / `end_turn`) |
| `user_facts` | Durable facts and preferences learned about the user (CRUD via `memory` tool or `/api/memories`) |
| `documents` | Locally indexed files (`.pdf`, `.docx`, `.pptx`, `.xlsx`, text) crawled by `rag_indexer.py` |
| `emails` & `calendar` | Optional local Outlook emails and schedule events (when enabled) |

### Background Indexing & State
- `amigo/core/rag_indexer.py` runs low-priority background incremental indexing so foreground voice/LLM latency stays snappy.
- Runtime state for proactive routines and reminders persists locally in JSON (`proactive_state.json`, `amigo_reminders.json`).

---

## 🏗️ Async Initialization Pipeline

```text
┌─────────────────────────────────────────────────────────────┐
│                   initialize_amigo_async()                  │
├─────────────────────────────────────────────────────────────┤
│  Background Initialization (Non-blocking UI startup)        │
│  ├─► Local PrismML llama-server + model loading             │
│  ├─► Memvid RAG engine initialization                       │
│  ├─► Low-priority background document indexer               │
│  ├─► Web search warm-up                                     │
│  ├─► Reminder/task scheduler thread                         │
│  └─► Global Alt+V hotkey service registration               │
│                                                             │
│  Proactive Intelligence Engine:                             │
│  └─► Battery, focus check-ins, weather/calendar, briefings  │
└─────────────────────────────────────────────────────────────┘
```

---

## 🛠️ Project Structure

```text
amigo-main/
├── AMIGO_RULES.md                  # Engineering rules & anti-hardcoding principles
├── setup.py                        # Automated Python/UI/model setup script
├── requirements.txt                # Python dependencies
├── amigo/
│   ├── __init__.py                 # Public API exports
│   ├── core/
│   │   ├── __init__.py
│   │   ├── dialogue.py             # Structured ToolResult contract & unified reply engine
│   │   ├── llm_agent.py            # Local PrismML llama-server client, model discovery & sampling
│   │   ├── proactive_intelligence.py # Background alerts, focus sessions & morning briefing
│   │   ├── rag_engine.py           # Memvid memory capsule, Tantivy retrieval & fact memory
│   │   ├── rag_indexer.py          # Low-priority background document crawler/indexer
│   │   └── reminder_timer.py       # Timers, scheduled reminders & untimed tasks engine
│   ├── services/
│   │   ├── __init__.py
│   │   ├── app_opener.py           # Windows app discovery/launcher & file/folder finder
│   │   ├── calendar_integration.py # Optional Outlook COM calendar (disabled by default)
│   │   ├── content_generator.py    # Draft routing, clipboard paste/preserve & destinations
│   │   ├── get_media.ps1           # WinRT media session helper script
│   │   ├── mail_integration.py     # Optional Outlook COM mail read/draft (disabled by default)
│   │   ├── os_automation.py        # OS controls, windows, shortcuts, power, volume, brightness
│   │   ├── screen_vision.py        # GDI capture, WinOCR, UI tree fusion & multimodal Q&A
│   │   ├── weather.py              # Thread-safe live weather telemetry
│   │   └── web_search.py           # Multi-provider search, readability, images, stocks, YouTube
│   ├── ui/
│   │   ├── __init__.py
│   │   ├── server.py               # Flask REST API, action card builders & SSE event stream
│   │   └── hotkey_service.py       # Global Windows Alt+V wake hotkey
│   ├── utils/
│   │   ├── __init__.py
│   │   ├── calculate.py            # Safe arithmetic evaluator
│   │   ├── common.py               # Shared helpers (env parsing, Outlook MAPI, path checks)
│   │   ├── network_utils.py        # Connectivity probe
│   │   ├── tool_registry.py        # 14 core tool schemas, ReAct loop & execution handlers
│   │   └── tts.py                  # Supertonic 3 TTS & Faster-Whisper STT
│   └── lib/llama/                  # Bundled llama-server binaries & backends
├── scripts/
│   └── amigo_main.py               # CLI voice/keyboard entrypoint with barge-in monitoring
├── tests/
│   ├── test_amigo_capabilities.py
│   ├── test_document_evidence.py
│   ├── test_memory_and_rag_reliability.py
│   ├── test_turn_context_and_attached_memory.py
│   ├── held_out_eval_set.py
│   ├── confusing_prompts.md
│   └── guard_allowlist.json
├── ui_app/                         # React 19 + Vite 6 + Tailwind CSS 4 frontend
│   ├── src/
│   │   ├── components/             # ActionCardDeck, ChatWorkspace, IntentBridgeHUD, KineticText, OrbVisualizer, SettingsPage, etc.
│   │   ├── services/assistantApi.ts
│   │   ├── utils/
│   │   └── types.ts
│   └── dist/                       # Compiled production bundle
├── models/                         # Local GGUF & Supertonic 3 model weights
├── rag_data/                       # Local Memvid memory store & uploads
└── assets/                         # Audio cues & static assets
```

---

## ⚡ Quick Start & Installation

### Prerequisites (Windows)
1. **Windows 10/11** (primary target for OS automation, WinOCR, and global hotkey).
2. **Python 3.10+** installed and added to `PATH`.
3. **Node.js** *(optional — only needed if rebuilding `ui_app/` from source)*.

### 1. Run Setup
```bash
python setup.py
```
This automatically:
1. Installs Python dependencies from `requirements.txt`.
2. Checks the pre-built Web Dashboard (`ui_app/dist`), rebuilding it if missing and `npm` is available.
3. Creates `models/` and `rag_data/` directories.
4. Verifies the bundled `llama-server` binary.
5. Checks local LLM, **Faster-Whisper** STT, and **Supertonic 3** TTS assets (the LLM downloads automatically via Hugging Face on first launch if missing).

---

## 🎯 Running Amigo

### 1. Web Dashboard (Recommended)
```bash
python -m amigo.ui.server
```
Open **`http://localhost:5000`** in your browser.
- Floating, docked right, docked bottom, and fullscreen modes.
- 6 orb visualizers, 8 color themes, and 4 kinetic typography animations.
- Live timers, persisted reminder/task checklists, weather, stock, and media cards.
- Global **`Alt+V`** hotkey works from any Windows app.
- Real-time SSE streaming for assistant state, media, reminders, and RAG indexing.

### 2. Terminal Voice / Keyboard Mode
```bash
python scripts/amigo_main.py
```
Includes interactive voice/keyboard mode with barge-in interruption monitoring.

### 3. Frontend Development Mode (Hot Reload)
```bash
# Terminal 1: Backend
python -m amigo.ui.server

# Terminal 2: Frontend (React dev server)
cd ui_app && npm install && npm run dev
```

---

## 🗣️ Supported Voice & Text Commands

| Category | Example Voice / Text Prompts |
|---|---|
| **Document Intelligence** | *"What is the total amount in my electricity bill?"*, *"Summarize this PDF"*, *"Ask my invoice for the due date"* |
| **File Search & Actions** | *"Find my tax report"*, *"Open invoice.pdf"*, *"Reveal that file in Explorer"*, *"Copy its file path"* |
| **App Launching & Closing** | *"Open Spotify"*, *"Launch Visual Studio Code"*, *"Close Notepad"*, *"Quit Chrome"* |
| **Desktop Input & Shortcuts** | *"Type Hello World into Notepad"*, *"Press Ctrl+S"*, *"Press Alt+Tab"* |
| **Window Management** | *"Minimize all windows"*, *"Maximize this window"*, *"Switch window"* |
| **Draft & Clipboard Delivery** | *"Draft a reply email and paste it into Outlook"*, *"Rewrite what's on my clipboard"*, *"Read my clipboard"*, *"Revert the last draft"* |
| **Timers** | *"Set a timer for 5 minutes for tea"*, *"Change my tea timer to 10 minutes"*, *"Cancel the timer"* |
| **Scheduled Reminders** | *"Remind me to call Raj tomorrow at 10 AM"*, *"Move that reminder to 2 PM"*, *"Snooze it for 15 minutes"* |
| **Untimed Tasks / To-Dos** | *"Add 'fix sidebar CSS' to my tasks with high priority"*, *"List my tasks"*, *"Mark 'fix sidebar CSS' as done"*, *"Clear the time on that reminder"* |
| **Focus & Briefings** | *"Start a 30-minute focus session"*, *"Give me my morning briefing"* |
| **Live Weather** | *"What's the weather today?"*, *"Weather in Tokyo"*, *"What's the temperature in Paris?"* |
| **Music & YouTube** | *"Play Interstellar soundtrack on YouTube"*, *"Play relaxing jazz"* |
| **Media Control** | *"Pause music"*, *"Resume playback"*, *"Next song"*, *"Previous track"*, *"What's playing?"* |
| **System & Settings** | *"Set volume to 50%"*, *"Mute volume"*, *"Set brightness to 80%"*, *"Turn on night light"*, *"Toggle dark mode"* |
| **OS Power & Status** | *"Lock my PC"*, *"Sleep PC"*, *"Restart PC"*, *"Cancel shutdown"*, *"Check system status"* |
| **Web Search & Stocks** | *"Search the web for quantum computing"*, *"Show images of Kyoto"*, *"What is Apple's stock price?"* |
| **Date & Time** | *"What time is it?"*, *"What time is it in London?"*, *"What is today's date?"* |
| **Memory & Timeline** | *"Remember that my favorite editor is VS Code"*, *"What did I ask earlier?"*, *"List my saved facts"*, *"Forget my favorite editor"* |
| **Email & Calendar** *(optional)* | *"Check my unread emails"*, *"Search emails for invoice"*, *"What is on my calendar today?"*, *"Draft an email to..."* |
| **Screen Vision** | *"What's on my screen?"*, *"Read the text in this window"*, *"Take a screenshot"* |
| **File Upload** | Drag & drop PDFs/images in the dashboard for instant Q&A and analysis |
| **Multi-Step Chains** | *"Open Notepad and type Hello World"*, *"Minimize all windows and check weather in Tokyo"* |
| **Confirmations** | *"Yes, go ahead"* / *"Cancel that"* when prompted for sensitive actions |

---

## 🔌 REST API Endpoints

The Flask backend exposes a full REST API + SSE stream for the React dashboard and local integrations:

| Endpoint | Method | Description |
|---|---|---|
| `/api/assistant/process` | POST | Universal assistant query processor (ReAct + `dialogue.py`) |
| `/api/assistant/process/action` | POST | Execute action callbacks from UI cards |
| `/api/action/execute` | POST | Alias for UI action execution |
| `/api/feedback` | POST | Submit user feedback for a turn |
| `/api/transcribe` | POST | Offline speech-to-text transcription |
| `/api/speak` | POST | Synthesize & play text-to-speech |
| `/api/stop-speaking` | POST | Stop active TTS playback |
| `/api/listen` | POST | Trigger listening state |
| `/events` | GET | Server-Sent Events (SSE) stream for real-time updates |
| `/api/status` | GET | Current assistant state & active model info |
| `/api/system-stats` | GET | Live CPU, RAM, and battery metrics |
| `/api/active-state` | GET | Active runtime context state |
| `/api/health` | GET | Health check |
| `/api/shutdown` | POST | Graceful server shutdown |
| `/api/query` | POST | Direct query endpoint |
| `/api/quick-action` | POST | Predefined quick actions |
| `/api/history` | GET | Conversation history |
| `/api/history/<turn_id>` | DELETE | Delete a specific conversation turn |
| `/api/memories` | GET/POST | List or create persistent user memory facts |
| `/api/memories/<memory_id>` | PUT/PATCH/DELETE | Update or delete a memory fact |
| `/api/memory/settings` | GET/POST | Read/update memory settings |
| `/api/clear-memory` | POST | Clear conversations / RAG memory |
| `/api/settings` | GET/POST | Read/write app settings |
| `/api/user-profile` | GET/POST | Read/write user identity & preferences |
| `/api/voices` | GET/POST | List or change TTS voice |
| `/api/models` | GET/POST | Discover or switch local LLM models |
| `/api/weather` | GET | Live weather data |
| `/api/stock` | GET | Live stock/crypto quote |
| `/api/media/status` | GET | Current OS media session info |
| `/api/media/control` | POST | Media playback & volume control |
| `/api/reminders` | GET/POST/DELETE | Manage timers, scheduled reminders, and untimed tasks |
| `/api/reminders/<reminder_id>/toggle` | POST | Toggle and persist completion state for a reminder/task |
| `/api/upload` | POST | Upload a file/image for instant analysis |
| `/api/rag/status` | GET | RAG index statistics |
| `/api/rag/search` | POST | Semantic search across memory collections |
| `/api/rag/debug-search` | POST | Debug search with scoring breakdown |
| `/api/rag/reindex` | POST | Trigger manual background re-indexing |
| `/api/emails` | GET | Recent emails *(Outlook, opt-in)* |
| `/api/emails/unread` | GET | Unread emails *(Outlook, opt-in)* |
| `/api/emails/search` | POST | Search emails *(Outlook, opt-in)* |
| `/api/calendar` | GET | Today's calendar events *(Outlook, opt-in)* |
| `/api/calendar/upcoming` | GET | Upcoming calendar events *(Outlook, opt-in)* |
| `/api/proactive/status` | GET | Proactive engine status |
| `/api/proactive/config` | GET/POST | Read/update proactive configuration |
| `/api/proactive/dismiss` | POST | Dismiss a proactive suggestion |
| `/api/proactive/acknowledge` | POST | Acknowledge a proactive suggestion |
| `/api/proactive/trigger` | POST | Trigger a proactive check |
| `/api/hotkey/status` | GET | Global `Alt+V` hotkey service status |

---

## ⚙️ Key Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `AMIGO_TEXT_MAX_TOKENS` | `3072` | Max tokens for non-voice text replies |
| `AMIGO_STREAM_MAX_TOKENS` | `2048` | Max tokens for streamed replies |
| `AMIGO_THINKING_MAX_TOKENS` | `3072` | Max tokens when reasoning mode is enabled |
| `AMIGO_AGENT_MAX_TOKENS` | `2048` | Max tokens per agent tool-calling step |
| `AMIGO_VOICE_MAX_TOKENS` | `320` | Max tokens for concise spoken replies |
| `AMIGO_LLM_N_CTX` | `8192` | Context window size for `llama-server` |
| `AMIGO_ENABLE_OUTLOOK_MAIL` | `0` | Set to `1` to enable local Outlook COM email integration |
| `AMIGO_ENABLE_OUTLOOK_CALENDAR` | `0` | Set to `1` to enable local Outlook COM calendar integration |

---

## 🔒 Privacy & Local Processing

- All LLM reasoning and tool calling run locally on your machine via **PrismML `llama-server`**.
- All speech recognition (STT) runs locally via **`faster-whisper`**.
- All neural speech synthesis (TTS) runs locally via **`supertonic` (Supertonic 3)**.
- Screen OCR runs locally via Windows Media OCR (`winocr`).
- Memvid memory capsules, indexed documents, reminders/tasks, and profiles stay entirely on your local filesystem.
- Optional Outlook integrations (when explicitly enabled) are read-only plus draft creation—Amigo never auto-sends emails.
- Zero cloud LLM API keys, zero analytics, zero telemetry tracking.
