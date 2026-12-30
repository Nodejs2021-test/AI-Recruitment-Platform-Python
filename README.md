# AI Recruitment Platform - Python Backend (FastAPI)

## Overview
High-performance asynchronous Python backend built with **FastAPI**, **Pydantic v2**, and **Supabase Python Client**, replicating 100% of the Node.js backend capabilities while reducing server load and providing horizontal scalability.

## Key Features
- **47+ REST Endpoints** across 5 modules: Auth, Jobs, Candidates, Assessments, Interviews.
- **10 Gemini AI Agents** (`gemini-2.5-flash-lite`):
  - Resume Parser Agent
  - Job Description Agent
  - Talent Match Agent
  - Assessment Question Generator Agent
  - Assessment Evaluator Agent
  - Comprehensive Test Report Agent
  - Rejection Coaching Feedback Agent
  - Resume Optimizer & ATS Matcher Agent
  - Dynamic 8-Turn Video Interview Generator Agent
  - Video Interview Evaluator Agent
- **Supabase Integration**: Shares the exact same Supabase database (`https://hnijdkzpwgtakhmjjpeh.supabase.co`), Auth, and Storage bucket (`resumes`).
- **Asynchronous Background Processing**: Non-blocking background tasks for resume parsing, adaptive question streaming, and AI evaluation.
- **Security & Reliability**: JWT Bearer verification, role-based access control (`ADMIN`, `HR`, `CANDIDATE`), rate limiting, request deduplication, and HTTP security headers.

## Setup & Running Locally

### 1. Requirements
Ensure Python 3.10+ is installed:
```bash
python -m pip install -r requirements.txt
```

### 2. Environment Variables
The `.env` file is already configured with your project's Supabase, Gemini, and SMTP credentials.

### 3. Supabase Schema
For a new database, apply the root `supabase_schema.sql` before starting the API. For an existing database, apply `migrations/phase1_schema_sync.sql` from the repository root in the Supabase SQL Editor before deploying the interview approval workflow. This migration adds timezone-aware interview fields and the database uniqueness indexes used to prevent double bookings.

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
python -m pip install pytest
python -m pytest tests
```
The tests use an in-memory database and never contact Supabase, Gemini or SMTP.
