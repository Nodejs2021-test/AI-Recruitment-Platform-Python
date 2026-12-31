import logging

import httpx
from supabase import create_client, Client, ClientOptions

from app.core.config import settings

logger = logging.getLogger("supabase")

if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
    raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be configured.")


def _create_http_client() -> httpx.Client:
    # Queries run in worker threads. HTTP/1.1 gives each thread its own pooled connection;
    # a single multiplexed HTTP/2 connection is not reliable when shared between threads.
    return httpx.Client(
        http2=False,
        timeout=httpx.Timeout(20.0, connect=10.0),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        follow_redirects=True,
    )


supabase_admin: Client = create_client(
    settings.SUPABASE_URL,
    settings.SUPABASE_SERVICE_ROLE_KEY,
    options=ClientOptions(httpx_client=_create_http_client()),
)

_auth_http_client = _create_http_client()


def create_supabase_auth_client() -> Client:
    """Create an isolated client for user sign-in/refresh so supabase_admin keeps service_role headers."""
    return create_client(
        settings.SUPABASE_URL,
        settings.SUPABASE_SERVICE_ROLE_KEY,
        options=ClientOptions(
            httpx_client=_auth_http_client,
            auto_refresh_token=False,
            persist_session=False,
        ),
    )


def ensure_resumes_bucket_exists():
    try:
        buckets = supabase_admin.storage.list_buckets()
        exists = False
        for b in buckets:
            name = getattr(b, 'name', None) or (b.get('name') if isinstance(b, dict) else None)
            if name == 'resumes':
                exists = True
                break

        if not exists:
            logger.info("Resumes storage bucket not found. Attempting to create programmatically...")
            supabase_admin.storage.create_bucket(
                'resumes',
                options={
                    'public': False,
                    'file_size_limit': 10485760, # 10MB
                    'allowed_mime_types': [
                        'application/pdf',
                        'application/msword',
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
                    ]
                }
            )
            logger.info("Successfully created 'resumes' storage bucket.")
        else:
            logger.info("'resumes' storage bucket verified.")
    except Exception as err:
        logger.warning(f"Warning: storage bucket check failed: {err}")
