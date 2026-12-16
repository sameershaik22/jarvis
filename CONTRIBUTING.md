# Contributing to Jarvis AI

Thank you for helping improve Jarvis. Please keep contributions focused, testable, evidence-based, and respectful of privacy.

## Before you start
1. Search existing issues and pull requests for duplicates.
2. Open an issue before substantial features, architecture changes, or provider integrations.
3. Never commit API keys, database URLs, tokens, .env files, private lead data, or customer information. Use synthetic examples and safe placeholders.
4. Do not add research or outreach behavior that violates provider terms, privacy requirements, or applicable law.

## Backend setup
Use Python 3.12 (the CI workflow tests Python 3.12).

    cd backend
    python -m venv .venv
    # Windows PowerShell: .venv\Scripts\Activate.ps1
    # macOS/Linux: source .venv/bin/activate
    python -m pip install -r requirements.txt
    python -m playwright install chromium
    python -m pytest -q

Some browser-backed tests require Playwright Chromium.

## Frontend setup
Use Node.js 20 and npm.

    cd frontend
    npm ci
    npx tsc --noEmit
    npm run build

These are the frontend checks currently run by CI.

## Pull request expectations
- Link the related issue, if applicable.
- Explain the problem, behavior change, and trade-offs.
- Add or update tests for behavior changes.
- Update documentation and configuration examples.
- Include migration notes for database changes.
- State which checks you ran and any checks you could not run.
- Confirm no secrets, personal data, or unrelated generated files are included.
- Confirm that you have the right to submit the contribution under the repository's MIT License.

Maintainers may request changes or close contributions that are unsafe, out of scope, or inconsistent with the project direction. Contributions intentionally submitted for inclusion are offered under the repository license; this is not a copyright assignment.
