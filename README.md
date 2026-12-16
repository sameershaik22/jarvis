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

- **Backend:** FastAPI, Pydantic, SQLAlchemy, and Alembic.
- **Frontend:** Next.js and TypeScript.
- **Database:** PostgreSQL, with Neon used for hosted database deployment.
- **Research integrations:** configured search and video-platform data sources.
- **Exports:** structured CSV and Excel reports.

The system is intended to run as a shared cloud workspace for the team. Research availability depends on the external API credentials and deployment configuration supplied by the operator.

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

## Roadmap

See [ROADMAP.md](ROADMAP.md) for current priorities and potential contributor tasks.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening an issue or pull request. Use [GitHub Issues](https://github.com/sameershaik22/jarvis/issues) for bug reports and feature requests.

Do not include API keys, database credentials, private lead data, or other sensitive information in issues, logs, screenshots, or pull requests. Report vulnerabilities privately; see [SECURITY.md](SECURITY.md).

## License

Jarvis AI is licensed under the [MIT License](LICENSE). Third-party dependencies and external services remain subject to their own licenses and terms.
