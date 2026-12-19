# Jarvis AI — Research and Lead Generation Agent

[![CI](https://github.com/sameershaik22/jarvis/actions/workflows/ci.yml/badge.svg)](https://github.com/sameershaik22/jarvis/actions/workflows/ci.yml)

Jarvis AI is an AI-assisted research workspace for discovering and qualifying business leads. The project focuses on podcast and creator research, evidence-backed lead qualification, contact discovery, persistent lead storage, and exportable reports.

## What it is designed to do

- Accept a research brief and target criteria.
- Discover relevant podcasts, creators, and production businesses.
- Evaluate channel and publishing activity against qualification criteria.
- Identify hosts and relevant business contacts rather than treating every guest as a lead.
- Collect supporting evidence from public sources and record verification notes.
- Store research results in PostgreSQL.
- Export structured lead reports in CSV or Excel format.

## Architecture

```mermaid
flowchart LR
    UI["Next.js workspace"] <-->|"API requests and results"| API["FastAPI /api/v1"]
    API -->|"Start a research task"| Research["Research and qualification"]
    Research -->|"Record supporting sources"| Evidence["Evidence capture"]
    Research -->|"Save tasks and leads"| DB[("PostgreSQL")]
    Evidence -->|"Save evidence records"| DB
    API -->|"Read saved results and evidence"| DB
    API -->|"Request a report"| Export["CSV and Excel export"]
    DB -->|"Read filtered lead rows"| Export
    Export -->|"Return the report"| API
```

| Component | What it does |
| --- | --- |
| Next.js workspace | Displays the dashboard, research results, and export controls. Its [API client](frontend/src/lib/api.ts) calls the backend. |
| FastAPI backend | Mounts the [versioned router](backend/app/api/v1/router.py) from the [application entry point](backend/app/main.py). It handles research, evidence, and export requests. |
| Research and qualification | The [research workflow](backend/app/services/research_workflow.py) starts tasks, evaluates candidates, and stores the resulting leads and assessments. |
| Evidence capture | [Persistence helpers](backend/app/services/persistence.py) append source URLs and notes. The [research endpoints](backend/app/api/v1/research.py) expose saved evidence separately from the results list. |
| PostgreSQL | The [SQLAlchemy models](backend/app/db/models.py) define tasks, leads, contacts, evidence, and export records; [Alembic migrations](backend/alembic/) manage schema changes. |
| CSV and Excel export | The [export routes](backend/app/api/v1/export.py) use the [export service](backend/app/services/export_service.py) to create reports from filtered stored leads. |

The shared workspace uses PostgreSQL (Neon for the hosted deployment). Research provider availability depends on the credentials and deployment configuration supplied by the operator.

## Repository layout

```text
jarvis/
├── backend/
│   ├── alembic/       # Database migrations
│   ├── app/
│   │   ├── api/       # Versioned API and streaming endpoints
│   │   ├── db/        # Database models and sessions
│   │   ├── schemas/   # Request and response schemas
│   │   └── services/  # Research, qualification, and export logic
│   └── tests/
└── frontend/          # Next.js application
```

## Local development

### Backend

Configure the database URL and required research-provider credentials in your local environment. Do not commit `.env` files or API keys.

```bash
cd backend
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m alembic upgrade head
uvicorn app.main:app --reload
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000).

## Configuration

Set the database connection string and the API credentials required by the enabled research providers in the deployment environment. Keep secrets in the hosting provider's environment settings or a local, ignored `.env` file.

## Operating principles

- Prefer verifiable business leads over unqualified channel lists.
- Preserve source evidence and distinguish verified facts from inferred details.
- Make research criteria configurable rather than hard-coding one industry or niche.
- Keep partial task results visible and avoid requiring a local browser agent for normal team access.

## Project status

This repository is an actively evolving project. Available integrations and workflow stages depend on the current deployment and configured provider access. Verify the deployed environment before relying on a particular integration or export path.


## Architecture

```mermaid
flowchart LR
    User["User"] --> Frontend["Frontend (frontend/)"]
    Frontend --> Backend["Backend API (backend/)"]
    Backend --> Agent["Jarvis Agent"]
```
