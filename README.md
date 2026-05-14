# Data Cow — a real AI assistant

The aim of this project is to have a truly smart and capable AI assistant that follows you during the day as a real-life assistant would. Data Cow continuously ingests context from your documents and environment, processes it locally, and exposes it through an orchestrated agent that you can query via a web chat interface.

## Components

1. **Document Collector** — syncs remote files (Google Drive, S3, NAS) to local storage via rclone, tracking metadata in MongoDB
2. **Document Parser Backend** — 5-stage pipeline: layout-aware parsing (Docling), OCR (Mistral), semantic chunking, embedding, and storage in Milvus + MongoDB
3. **Agent Backend** — Flask REST API with an orchestrator-subagent system built on LangChain/LangGraph
4. **Inference Layer** — local Gemma 4 4B served via LMStudio on Ollama (~75 tok/s), shared by the agent and all processing pipelines
5. **Web Frontend** — React + TypeScript chat interface for interacting with the agent
6. **Mobile App** — Flutter app that continuously records video and streams MP4s to the backend for processing

---

## Data Collection

### Documents
A document collector service uses rclone to automatically sync remote storage to `local-documents/`. A watchdog detects new files and triggers the parser backend. Because the model is small but the document load is large, retrieval uses a multi-layer approach: the agent first queries a document catalogue (document UUIDs paired with summary embeddings) to narrow scope before doing a full chunk search, which significantly improves negative retention rates.

Documents are parsed with Docling (locally, layout-aware), then embedded using `text-embedding-gemma-300m` hosted on LMStudio. The pipeline extracts both text and images so images are available to the LLM when producing responses.

### Video
A Flutter iOS/Android app continuously records video and periodically uploads MP4 files to the agent backend via REST. Each video passes through a 5-stage pipeline:

1. **Diarization** — speaker segmentation via librosa + pyannote.audio
2. **Transcription** — WhisperX with speaker identification
3. **Feature extraction** — VLM (Gemma 4) extracts rich contextual metadata
4. **Calendar extraction** — named entity recognition produces draft calendar events for user approval
5. **Indexing** — transcriptions + metadata stored in a dedicated Milvus collection for agent retrieval

### Speaker Recognition

Speaker identity is resolved across sessions in two stages of the video pipeline.

**Stage 5 — WhisperX + embedding extraction**
WhisperX transcribes and word-aligns the audio, then pyannote's `DiarizationPipeline` separates turns into anonymous per-video labels (`SPEAKER_00`, `SPEAKER_01`, …) using a cosine clustering threshold of 0.75. For every segment longer than 1.5 s, a 256-dim voice embedding is extracted with `pyannote/wespeaker-voxceleb-resnet34-LM` (ResNet34 trained on VoxCeleb) and saved to `diarizationout/segments.json`.

**Stage 6 — Speaker match**
All embeddings for each pyannote label are mean-pooled into a normalized centroid and searched against a persistent Milvus collection called `speaker_register` (FLAT index, cosine similarity). If the best hit scores ≥ 0.5, the label resolves to the existing `speaker_<n>` ID. If nothing matches, the speaker is auto-enrolled as a new `speaker_<n>` — up to 5 of their longest-turn embeddings are stored for future matching. Transcript files are then rewritten in-place, replacing anonymous labels with the persistent IDs.

**Name assignment**
Speaker IDs like `speaker_1` are opaque until the VLM (Gemma 4) infers a name from transcript content and keyframes. When a name is resolved, the `update_speaker_name` agent tool rewrites all transcript files for that video and updates the Milvus `speaker_register` entry so future videos match that voice directly to the resolved name.

---

## Inference Layer

All LLM and embedding inference runs locally through LMStudio on an Ollama backend, exposed at `0.0.0.0:1234/v1`. The model is Gemma 4 4B — used for the processing pipelines, embeddings (`text-embedding-gemma-300m`), and the main agent. Parallel instances are enabled with a 1024-token concurrent context, achieving ~75 tok/s.

---

## Agent Layer

Agents are built exclusively with LangChain/LangGraph using an orchestrator–subagent layout. This keeps each model instance focused and avoids saturating the small model's context window.

| Agent | Responsibility |
|---|---|
| **Orchestrator** | Plans tasks, routes to subagents, aggregates responses |
| **Research Agent** | Multi-layer RAG over document catalogue + chunk collections in Milvus |
| **SQL Agent** | Executes queries against PostgreSQL (chat history, structured app data) |
| **Calendar Agent** | Reads and writes events via Google Calendar API (OAuth) |
| **Transcript Analyzer** | Processes video transcriptions and associated VLM metadata |

---

## Architecture

```
iPhone App          Remote Storage (Google Drive, S3, NAS)
     │                          │
     │                 rclone Document Collector
     │                 (port 8001, watchdog)
     │                          │
     │                   local-documents/
     │                          │
     │                          ▼
     │                    MongoDB ◄─── document metadata
     │                          │
     │                          ▼
     │              Document Parser Backend
     │              (Docling → OCR → Chunk → Embed)
     │                    │           │
     │                    ▼           ▼
     │                 Milvus      MongoDB
     │             (vector chunks) (chunks + images)
     │
     │  [MP4 upload]
     └──────────────────────────────────────────┐
                                                ▼
                                   Agent Backend (Flask, port 5001)
                           ┌───────────────────────────────────────┐
                           │           Orchestrator Agent           │
                           │  ┌─────────────────────────────────┐  │
                           │  │  Research Agent  (Milvus RAG)   │  │
                           │  ├─────────────────────────────────┤  │
                           │  │  SQL Agent       (PostgreSQL)   │  │
                           │  ├─────────────────────────────────┤  │
                           │  │  Calendar Agent  (Google API)   │  │
                           │  ├─────────────────────────────────┤  │
                           │  │  Transcript Analyzer (video)    │  │
                           │  └─────────────────────────────────┘  │
                           └───────────────────────────────────────┘
                                                │
                                                ▼
                                    PostgreSQL  │  Milvus
                                  (chats/users) │ (video segments)
                                                │
                                                ▼
                                    Web Frontend (React, port 3000)
```

---

## Stack

| Layer | Technology |
|---|---|
| Agent framework | LangChain, LangGraph |
| LLM / embeddings | Gemma 4 4B, text-embedding-gemma-300m via LMStudio |
| Document parsing | Docling, Mistral AI OCR |
| Audio processing | pyannote.audio 3.1.1, WhisperX, librosa |
| Vector DB | Milvus 2.6.5 (+ MinIO, ETCD) |
| Document DB | MongoDB |
| Relational DB | PostgreSQL |
| Backend API | Python 3.11, Flask |
| Frontend | React 18, TypeScript, Vite, Material-UI |
| Mobile | Flutter (iOS / Android) |
| Infra | Docker Compose |

---

## Getting Started

### Prerequisites
- Docker and Docker Compose
- LMStudio running locally with Gemma 4 4B and `text-embedding-gemma-300m` loaded, exposed on port 1234
- rclone configured if you want remote document sync
- A Google Cloud project with Calendar API enabled (for the calendar agent)

### Configuration
Copy and fill in `.env` at the project root. Key variables:

```env
# LLM
LLM_BASE_URL=http://host.docker.internal:1234/v1

# MongoDB
MONGODB_USERNAME=...
MONGODB_PASSWORD=...

# PostgreSQL
POSTGRES_USER=...
POSTGRES_PASSWORD=...

# Google OAuth (calendar agent)
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
GOOGLE_REDIRECT_URI=http://localhost:5001/auth/google/calendar/callback

# Frontend
VITE_API_BASE_URL=http://localhost:5001
FRONTEND_URL=http://localhost:3000
```

### Run

```bash
docker compose up -d
```

| Service | URL |
|---|---|
| Web frontend | http://localhost:3000 |
| Agent API | http://localhost:5001 |
| Document collector | http://localhost:8001 |
| pgAdmin | http://localhost:5433 |
| MinIO console | http://localhost:9001 |
