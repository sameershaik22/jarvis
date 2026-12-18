# Local development setup

This guide runs the Jarvis AI FastAPI backend and Next.js frontend locally. You need a PostgreSQL database and the provider credentials for the research integrations you plan to use.

## Prerequisites

- Python 3.11 or newer
- Node.js 20 LTS (npm is included)
- PostgreSQL 14 or newer, either local or hosted
- Git

## 1. Clone and configure the environment

From the repository root:

```bash
git clone https://github.com/sameershaik22/jarvis.git
cd jarvis
```

Copy the example environment file:

**macOS / Linux**
```bash
cp .env.example .env
```

**Windows PowerShell**
```powershell
Copy-Item .env.example .env
```

Edit `.env` and set at least:

- `DATABASE_URL`: your PostgreSQL connection string.
- `COMPANY_ACCESS_KEY`: replace the example/default value with a long, unique secret before exposing the app to a network.

Add credentials for the providers you intend to use, such as `GEMINI_API_KEY`, `OPENAI_API_KEY`, `TAVILY_API_KEY`, `SERPER_API_KEY`, `EXA_API_KEY`, `FIRECRAWL_API_KEY`, or `APOLLO_API_KEY`. Provider keys are optional at configuration time, but the corresponding integrations will not work without valid credentials.

Keep `.env` private. Never commit API keys, database passwords, or access keys.

## 2. Set up the backend

From the repository root:

**Windows PowerShell**
```powershell
cd backend
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
python -m alembic upgrade head
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

**macOS / Linux**
```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
python -m alembic upgrade head
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

The API should be available at:

- Health check: http://127.0.0.1:8000/health
- Interactive API docs: http://127.0.0.1:8000/docs

The backend reads the repository-root `.env` file. Keep the backend terminal running.

## 3. Set up the frontend

Open a second terminal at the repository root:

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:3000. During local development, the Next.js rewrite proxies `/api/*` requests to `http://127.0.0.1:8000` by default. If your backend runs elsewhere, set `INTERNAL_BACKEND_URL` in the frontend process environment to its base URL before starting Next.js.

## 4. Run the tests

In a terminal with the backend virtual environment activated:

```bash
cd backend
pytest -q
```

The test configuration uses a temporary SQLite database; it does not use the PostgreSQL database configured for local application development.

For frontend production-build validation:

```bash
cd frontend
npm run build
```

## Troubleshooting

- **Database connection errors:** confirm PostgreSQL is running and that `DATABASE_URL` includes the correct host, database, username, password, and SSL settings required by your provider.
- **Browser launch errors:** run `playwright install chromium` from the active backend virtual environment.
- **Research provider errors:** verify the relevant API key is present in the repository-root `.env` file and that the provider account has access.
- **Frontend cannot reach the API:** confirm the backend health endpoint responds on port 8000. If using a different host or port, configure `INTERNAL_BACKEND_URL` before starting Next.js.

## Deployment and security

This guide is for local development, not production deployment. Before exposing a deployment, set a strong `COMPANY_ACCESS_KEY`, use a managed database with appropriate network and SSL settings, configure only the required provider secrets in the hosting platform, and review the application's authentication and access-control configuration.
