import os
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
import logging

from app.core.config import settings
from app.core.supabase import ensure_resumes_bucket_exists
from app.core.security import get_client_ip, check_rate_limit, check_and_set_duplicate
from app.api.auth import router as auth_router
from app.api.jobs import router as jobs_router
from app.api.candidates import router as candidates_router
from app.api.assessments import router as assessments_router
from app.api.interviews import router as interviews_router
from app.api.agents import router as agents_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s")
logger = logging.getLogger("app")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup tasks
    logger.info("Initializing Supabase resources...")
    ensure_resumes_bucket_exists()
    uploads_dir = os.path.join(os.getcwd(), "uploads")
    os.makedirs(uploads_dir, exist_ok=True)
    yield
    # Shutdown tasks
    logger.info("Shutting down AI Recruitment Python API...")

app = FastAPI(
    title="AI Recruitment Platform API (Python)",
    description="High-performance asynchronous Python backend with Supabase and Gemini AI Agents",
    version="1.0.0",
    lifespan=lifespan
)

# 1. CORS Middleware
cors_origins = [o for o in settings.origins_list if o != "*"]
if settings.FRONTEND_URL:
    fe_url = settings.FRONTEND_URL.strip()
    if fe_url and not fe_url.startswith(("http://", "https://")):
        fe_url = f"https://{fe_url}"
    if fe_url not in cors_origins:
        cors_origins.append(fe_url)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=r"https://ai-recruitment.*\.onrender\.com|https?://localhost:\d+|https?://127\.0\.0\.1:\d+",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 2. Security Headers & Deduplication Middleware
@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # Rate Limiting check
    ip = get_client_ip(request)
    if not check_rate_limit(ip, limit=10000, window_seconds=900):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": "Too many requests, please try again later."}
        )

    # Double-submission protection for idempotent mutating operations.
    if request.method in ("POST", "PUT", "DELETE") and not request.url.path.endswith("/next-question"):
        req_key = f"{ip}:{request.method}:{request.url.path}"
        if check_and_set_duplicate(req_key, cooldown_seconds=1.0):
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"error": "The request was submitted too recently. Please wait and try again."}
            )

    response: Response = await call_next(request)

    # Security Headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

# 3. Static Uploads Folder
uploads_path = os.path.join(os.getcwd(), "uploads")
os.makedirs(uploads_path, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_path), name="uploads")

# 4. Include Routers
app.include_router(auth_router)
app.include_router(jobs_router)
app.include_router(candidates_router)
app.include_router(assessments_router)
app.include_router(interviews_router)
app.include_router(agents_router)

# 5. Health Check
@app.get("/health", status_code=status.HTTP_200_OK)
async def health():
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "runtime": "Python FastAPI",
        "database": "Supabase PostgreSQL"
    }

# 6. Global Error Handlers (formats error as {"error": message} for frontend contract)
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.detail}
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    first_err = exc.errors()[0] if exc.errors() else {}
    msg = first_err.get("msg", "Validation error")
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"error": msg}
    )

@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error": "Internal Server Error"}
    )
