from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from supabase_auth.errors import AuthError, AuthRetryableError
from app.core.database import supabase_admin
from app.repositories.user_repository import user_repository
from typing import List, Optional
import hashlib
import logging
import threading
import time

logger = logging.getLogger("security")

security_scheme = HTTPBearer(auto_error=False)

# In-memory store for rate limiting: IP -> {count: int, reset_time: float}
_ip_request_map = {}

# In-memory store for deduplication: request_key -> timestamp
_active_requests = {}

# Verified tokens are remembered briefly so one page load does not repeat the same two lookups
# for each of its requests: sha256(token) -> (expires_at, user)
USER_CACHE_SECONDS = 30
_USER_CACHE_MAX_ENTRIES = 5000
_user_cache = {}
_user_cache_lock = threading.Lock()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_cached_user(token: str) -> Optional[dict]:
    with _user_cache_lock:
        entry = _user_cache.get(hash_token(token))
        return dict(entry[1]) if entry and entry[0] > time.monotonic() else None


def _cache_user(token: str, user: dict) -> None:
    now = time.monotonic()
    with _user_cache_lock:
        if len(_user_cache) >= _USER_CACHE_MAX_ENTRIES:
            for key in [k for k, (expires_at, _) in _user_cache.items() if expires_at <= now]:
                del _user_cache[key]
            if len(_user_cache) >= _USER_CACHE_MAX_ENTRIES:
                _user_cache.clear()
        _user_cache[hash_token(token)] = (now + USER_CACHE_SECONDS, dict(user))


def forget_token(token: str) -> None:
    with _user_cache_lock:
        _user_cache.pop(hash_token(token), None)


def forget_user(user_id: int) -> None:
    """Drop cached identities after a profile change or account deletion."""
    with _user_cache_lock:
        for key in [k for k, (_, user) in _user_cache.items() if user["id"] == user_id]:
            del _user_cache[key]


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown-ip"


def find_user_by_email(email: str, columns: str) -> Optional[dict]:
    """Look up a profile by email. Accounts created before emails were normalised may be mixed-case."""
    normalized = email.strip().lower()
    result = user_repository.table().select(columns).eq("email", normalized).maybe_single().execute()
    if result and result.data:
        return result.data
    pattern = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    result = user_repository.table().select(columns).ilike("email", pattern).limit(1).execute()
    return result.data[0] if result and result.data else None


def _resolve_user(token: str) -> dict:
    cached = get_cached_user(token)
    if cached:
        return cached

    invalid_token = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Your session is invalid or has expired. Please sign in again.",
    )
    try:
        auth_response = supabase_admin.auth.get_user(token)
        user = auth_response.user if auth_response else None
        if not user or not user.email:
            raise invalid_token
        profile = find_user_by_email(user.email, "id, email, fullName, phoneNumber, roles(name)")
    except HTTPException:
        raise
    except AuthRetryableError as err:
        raise _auth_unavailable(err)
    except AuthError:
        raise invalid_token
    except Exception as err:
        raise _auth_unavailable(err)

    if not profile:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User profile not found")

    role = profile.get("roles")
    resolved = {
        "id": profile["id"],
        "supabaseUid": user.id,
        "email": profile["email"],
        "fullName": profile.get("fullName", ""),
        "phoneNumber": profile.get("phoneNumber", ""),
        "role": role.get("name") if isinstance(role, dict) else "CANDIDATE",
    }
    _cache_user(token, resolved)
    return resolved


def _auth_unavailable(err: Exception) -> HTTPException:
    # An outage must not look like an expired session, or every user would be signed out.
    logger.error("Could not verify session: %s", err)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The sign-in service is temporarily unavailable. Please try again.",
    )


# These dependencies are plain functions on purpose: FastAPI runs them in a worker thread,
# so their blocking lookups do not stall other requests.
def get_current_user(
    request: Request, credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)
) -> dict:
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Missing authorization header"
        )
    user = _resolve_user(credentials.credentials)
    request.state.user_role = user["role"]  # lets error messages fit the audience
    return user


def get_optional_user(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)) -> Optional[dict]:
    if not credentials or credentials.credentials in ("null", "undefined", ""):
        return None
    try:
        return _resolve_user(credentials.credentials)
    except HTTPException:
        return None


def get_bearer_token(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)) -> Optional[str]:
    return credentials.credentials if credentials and credentials.credentials else None


def require_role(allowed_roles: List[str]):
    def role_checker(current_user: dict = Depends(get_current_user)):
        if current_user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Insufficient permissions"
            )
        return current_user
    return role_checker


def check_rate_limit(ip: str, limit: int = 10000, window_seconds: int = 900) -> bool:
    now = time.time()
    if len(_ip_request_map) > 1000:
        expired_keys = [k for k, v in _ip_request_map.items() if now > v["reset_time"]]
        for k in expired_keys:
            del _ip_request_map[k]

    client = _ip_request_map.get(ip)
    if not client or now > client["reset_time"]:
        _ip_request_map[ip] = {"count": 1, "reset_time": now + window_seconds}
        return True

    if client["count"] >= limit:
        return False

    client["count"] += 1
    return True


def build_request_key(identity: str, method: str, path: str, body: bytes) -> str:
    """Identify a repeated submission: same caller, same endpoint and same content."""
    return f"{hash_token(identity)}:{method}:{path}:{hashlib.sha256(body).hexdigest()}"


def check_and_set_duplicate(request_key: str, cooldown_seconds: float = 2.0) -> bool:
    now = time.time()
    # Purge old keys
    expired_keys = [k for k, v in _active_requests.items() if now - v > cooldown_seconds]
    for k in expired_keys:
        del _active_requests[k]

    if request_key in _active_requests:
        return True # Is duplicate
    _active_requests[request_key] = now
    return False


def release_request_key(request_key: str) -> None:
    """Allow an immediate retry after a request that failed on the server."""
    _active_requests.pop(request_key, None)
