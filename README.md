# AI Recruitment Platform - Python Backend (FastAPI)

## Overview
High-performance asynchronous Python backend built with **FastAPI**, **Pydantic v2**, and **Supabase Python Client**, replicating 100% of the Node.js backend capabilities while reducing server load and providing horizontal scalability.

## Key Features
- **47+ REST Endpoints** across 5 modules: Auth, Jobs, Candidates, Assessments, Interviews.
- **8 Gemini AI Agents** (`gemini-2.5-flash-lite`):
  - Resume Parser Agent
  - Job Description Agent
  - Assessment Question Writer and Reviewer (10 new questions per test, never repeated between candidates)
  - Comprehensive Test Report Agent
  - Rejection Coaching Feedback Agent
  - Resume Optimizer & ATS Matcher Agent
  - Dynamic 8-Turn Video Interview Generator Agent
  - Video Interview Evaluator Agent
- **Supabase Integration**: Shares the exact same Supabase database, Auth, and Storage bucket (`resumes`).
- **Asynchronous Background Processing**: Non-blocking background tasks for resume parsing, adaptive question streaming, and AI evaluation.
- **Security & Reliability**: JWT Bearer verification, role-based access control (`ADMIN`, `HR`, `CANDIDATE`), rate limiting, request deduplication, and HTTP security headers.

## Project Structure
```
app/
  main.py          FastAPI app, middleware and error handlers
  core/            settings, Supabase client, security, concurrency helpers
  models/          status and role values stored in the database
  schemas/         request validation (Pydantic)
  routers/         HTTP endpoints, no business rules
  services/        business rules; services/ai holds the Gemini agents
  repositories/    database access, one file per area
  utils/           email, CV files, skill names, parsing
tests/             pytest suite on an in-memory database
migrations/        SQL to run in the Supabase SQL Editor, in order
```
A request goes router -> service -> repository. Services never use the Supabase client for table queries directly.

## Setup & Running Locally

### 1. Requirements
Ensure Python 3.11+ is installed:
```bash
python -m pip install -r requirements.txt
```

### 2. Environment Variables
Copy `.env.example` to `.env` and fill in the Supabase, Gemini and SMTP values. If Gemini rejects `GEMINI_API_KEY`, the server log shows `AI_KEY_INVALID`: create a new key in Google AI Studio, replace the value and restart the server. The rest of the platform keeps working meanwhile.

### 3. Supabase Schema
For a new database, apply the root `supabase_schema.sql` before starting the API. For an existing database, apply `migrations/phase1_schema_sync.sql` from the repository root in the Supabase SQL Editor before deploying the interview approval workflow. This migration adds timezone-aware interview fields and the database uniqueness indexes used to prevent double bookings. Then apply `migrations/phase2_lookup_indexes.sql` (faster lookups) and `migrations/phase3_question_history.sql` (keeps assessment questions unique across candidates).

### 4. Start the Server
```bash
python run.py
```
Or with Uvicorn:
```bash
python -m uvicorn app.main:app --port 8001 --reload
```

- **API Base URL**: `http://localhost:8001`
- **Health Check**: `http://localhost:8001/health`
- **Interactive Swagger Docs**: `http://localhost:8001/docs`
- **ReDoc Documentation**: `http://localhost:8001/redoc`

### 5. Run the Tests
```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests
```
The tests use an in-memory database and never contact Supabase, Gemini or SMTP.

## Docker
The `Dockerfile` has two stages to run: `dev` reloads when code changes, `production` is the default.
```bash
docker build -t hiredesk-api .
docker run --env-file .env -p 8001:8001 hiredesk-api
```
`.env` is never copied into the image. Pass its values when the container starts. `--env-file` keeps quotes as part of a value, so write values in `.env` without quotes.

To run the frontend and backend together with live updates, use this from the folder that holds both projects:
```bash
docker compose -f docker-compose.dev.yml up --watch
```

## Releases
GitHub Actions (`.github/workflows/ci.yml`) runs the tests and builds the production image for every pull request and every change to `main`.
