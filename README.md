# Jarvis AI — Research and Lead Generation Agent

[![CI](https://github.com/sameershaik22/jarvis/actions/workflows/ci.yml/badge.svg)](https://github.com/sameershaik22/jarvis/actions/workflows/ci.yml)

Jarvis AI is an AI-assisted research workspace for discovering and qualifying business leads. It focuses on podcast and creator research, evidence-backed lead qualification, contact discovery, persistent lead storage, and exportable reports.

## Core workflow

- Accept a research brief and target criteria.
- Discover relevant podcasts, creators, and production businesses.
- Evaluate publishing activity and business fit against qualification criteria.
- Identify hosts and relevant business contacts rather than treating every guest as a lead.
- Capture supporting public-source evidence and verification notes.
- Persist research tasks and leads in PostgreSQL.
- Export structured lead reports in CSV or Excel format.

Research coverage depends on configured providers, credentials, and deployment. The project should distinguish verified evidence from inferred or unavailable details.

## Architecture

- **Frontend:** Next.js and TypeScript workspace.
- **Backend:** FastAPI, Pydantic, SQLAlchemy, and Alembic.
- **Database:** PostgreSQL; Neon is used for hosted deployment.
- **Research:** configured search and video-platform data sources.
- **Exports:** CSV and Excel reports.

The application is designed as a shared cloud workspace. See the current implementation and deployment configuration before assuming a provider or workflow is enabled.

## Repository layout

~~~text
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
~~~

## Local development

### Backend

Use Python 3.12, configure the database URL and any required research-provider credentials locally, and never commit environment files or API keys.

~~~bash
cd backend
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
python -m alembic upgrade head
cd ..
python -m pytest -q
~~~

### Frontend

Use Node.js 20 and the committed npm lockfile for reproducible installs.

~~~bash
cd frontend
npm ci
npm run dev
~~~

Open http://localhost:3000.

The same static checks used by CI can be run from the frontend directory:

~~~bash
npx tsc --noEmit
npm run build
~~~

## Operating principles

- Prefer verifiable business leads over unqualified channel lists.
- Preserve source evidence and distinguish verified facts from inferred details.
- Make research criteria configurable rather than hard-coding one industry or niche.
- Keep partial task results visible.
- Keep credentials server-side and out of source control.
- Respect provider terms, privacy requirements, and applicable law when collecting or using public information.

## Project status

Jarvis AI is actively evolving. Provider availability and workflow completeness depend on the current deployment and configured credentials. A successful CI run verifies only the checks in the workflow; it does not certify live provider access or production deployment behavior.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for current priorities and potential contributor tasks.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening an issue or pull request. Use [GitHub Issues](https://github.com/sameershaik22/jarvis/issues) for bug reports and feature requests.

Do not include API keys, database credentials, private lead data, or other sensitive information in issues, logs, screenshots, or pull requests. Report vulnerabilities privately; see [SECURITY.md](SECURITY.md).

## License

Jarvis AI is licensed under the [MIT License](LICENSE). Third-party dependencies and external services remain subject to their own licenses and terms.
