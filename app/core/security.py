from fastapi import Request, HTTPException, Security, Depends, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from typing import Optional, List
import time
import hashlib
import re
from app.core.supabase import supabase_admin

security_scheme = HTTPBearer(auto_error=False)

# In-memory store for rate limiting: ip -> {"count": int, "reset_time": float}
_ip_request_map = {}

# In-memory store for deduplication: request_key -> timestamp
_active_requests = {}

def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown-ip"

async def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)):
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Missing authorization header"
        )

    token = credentials.credentials
    try:
        auth_response = supabase_admin.auth.get_user(token)
        user = auth_response.user if auth_response else None

        if not user or not user.email:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Invalid or expired token"
            )

        res = supabase_admin.table("users").select("id, email, fullName, phoneNumber, roles(name)").eq("email", user.email).maybe_single().execute()
        user_profile = res.data if res else None

        if not user_profile:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: User profile not found"
            )

        role_name = user_profile.get("roles", {}).get("name") if isinstance(user_profile.get("roles"), dict) else "CANDIDATE"

        return {
            "id": user_profile["id"],
            "supabaseUid": user.id,
            "email": user_profile["email"],
            "fullName": user_profile.get("fullName", ""),
            "phoneNumber": user_profile.get("phoneNumber", ""),
            "role": role_name
        }
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid token"
        )

async def get_optional_user(credentials: Optional[HTTPAuthorizationCredentials] = Security(security_scheme)):
    if not credentials or not credentials.credentials:
        return None

    token = credentials.credentials
    if token in ("null", "undefined", ""):
        return None

    try:
        auth_response = supabase_admin.auth.get_user(token)
        user = auth_response.user if auth_response else None

        if not user or not user.email:
            return None

        res = supabase_admin.table("users").select("id, email, fullName, phoneNumber, roles(name)").eq("email", user.email).maybe_single().execute()
        user_profile = res.data if res else None
        if not user_profile:
            return None

        role_name = user_profile.get("roles", {}).get("name") if isinstance(user_profile.get("roles"), dict) else "CANDIDATE"

        return {
            "id": user_profile["id"],
            "supabaseUid": user.id,
            "email": user_profile["email"],
            "fullName": user_profile.get("fullName", ""),
            "phoneNumber": user_profile.get("phoneNumber", ""),
            "role": role_name
        }
    except Exception:
        return None

def require_role(allowed_roles: List[str]):
    def role_checker(current_user: dict = Depends(get_current_user)):
        if not current_user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized"
            )
        if current_user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Insufficient permissions"
            )
        return current_user
    return role_checker

def sanitize_string(val: str) -> str:
    if not isinstance(val, str):
        return val
    # Remove HTML tags and trim
    cleaned = re.sub(r'<[^>]*>', '', val)
    return cleaned.strip()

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
