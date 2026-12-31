import asyncio
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
import logging

from app.core.concurrency import shutdown_background_workers
from app.core.config import settings
from app.core.database import ensure_resumes_bucket_exists
from app.core.security import (
    build_request_key, check_and_set_duplicate, check_rate_limit, get_client_ip, release_request_key
)
from app.routers.assessments import router as assessments_router
from app.routers.auth import router as auth_router
from app.routers.candidates import router as candidates_router
from app.routers.interviews import router as interviews_router
from app.routers.jobs import router as jobs_router
from app.services.ai.errors import AIServiceError

logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s")
logger = logging.getLogger("app")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup tasks
    logger.info("Initializing Supabase resources...")
    await asyncio.to_thread(ensure_resumes_bucket_exists)
    yield
    # Shutdown tasks
    logger.info("Shutting down AI Recruitment Python API...")
    shutdown_background_workers()

app = FastAPI(
    title="AI Recruitment Platform API (Python)",
    description="High-performance asynchronous Python backend with Supabase and Gemini AI Agents",
    version="1.0.0",
    lifespan=lifespan
)

# 1. Request protection middleware (registered before CORS so that CORS wraps every response)
IDEMPOTENT_PATHS = (
    "/api/auth/login",
    "/api/auth/refresh",
    "/api/auth/logout",
    "/api/assessments/start",
    "/api/assessments/save-answer",
    "/api/interviews/next-question",
)

# Resume and job description files are limited to 10 MB; the rest allows for form fields.
MAX_REQUEST_BYTES = 12 * 1024 * 1024

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}

@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # Refuse oversized uploads before reading them into memory
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > MAX_REQUEST_BYTES:
        return JSONResponse(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            content={"error": "The upload is too large."}
        )

    # Rate Limiting check
    ip = get_client_ip(request)
    if not check_rate_limit(ip, limit=10000, window_seconds=900):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": "Too many requests, please try again later."}
        )

    # Double-submission protection: the same caller repeating the same content.
    request_key = None
    if request.method in ("POST", "PUT", "DELETE") and request.url.path not in IDEMPOTENT_PATHS:
        identity = request.headers.get("authorization") or ip
        request_key = build_request_key(identity, request.method, request.url.path, await request.body())
        if check_and_set_duplicate(request_key, cooldown_seconds=1.0):
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"error": "The request was submitted too recently. Please wait and try again."}
            )

    try:
        response: Response = await call_next(request)
    except Exception as exc:
        # Handled here rather than by the outermost handler so the response still gets CORS headers.
        logger.error(f"Unhandled exception: {exc}", exc_info=True)
        response = JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "Internal Server Error"}
        )

    if request_key and response.status_code >= 500:
        release_request_key(request_key)

    response.headers.update(SECURITY_HEADERS)
    return response

# 2. CORS Middleware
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

# 3. Include Routers
app.include_router(auth_router)
app.include_router(jobs_router)
app.include_router(candidates_router)
app.include_router(assessments_router)
app.include_router(interviews_router)

# 4. Health Check
@app.get("/health", status_code=status.HTTP_200_OK)
async def health():
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "runtime": "Python FastAPI",
        "database": "Supabase PostgreSQL"
    }

# 5. Global Error Handlers (formats error as {"error": message} for frontend contract)
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    # Services may raise {"error": ..., "field": ...} so the form can show the message next to the field.
    content = exc.detail if isinstance(exc.detail, dict) else {"error": exc.detail}
    return JSONResponse(status_code=exc.status_code, content=content)

@app.exception_handler(AIServiceError)
async def ai_error_handler(request: Request, exc: AIServiceError):
    role = getattr(request.state, "user_role", None)
    return JSONResponse(status_code=exc.http_status, content={"error": exc.message_for(role), "code": exc.code})

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    first_err = exc.errors()[0] if exc.errors() else {}
    msg = first_err.get("msg", "Validation error").removeprefix("Value error, ")
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"error": msg}
    )
