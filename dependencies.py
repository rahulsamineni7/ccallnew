import os
import time
import jwt
from typing import Optional
from fastapi import Depends, HTTPException, status, Header, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from backend.supabase_client import supabase

security = HTTPBearer(auto_error=False)

JWT_SECRET = (
    os.environ.get("JWT_SECRET")
    or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("GOOGLE_CLIENT_SECRET")
    or "zyphra-labs-auth-secret-key-2026"
)

# Set session lifespan to 1 year (365 days = 31,536,000s)
ONE_YEAR_SECONDS = 365 * 24 * 3600
# Keep SIX_MONTHS_SECONDS for backward compatibility with existing imports
SIX_MONTHS_SECONDS = ONE_YEAR_SECONDS

class ZyphraUser:
    def __init__(self, uid: str, uemail: str = "", metadata: dict = None):
        self.id = str(uid)
        self.email = str(uemail or "")
        self.user_metadata = metadata or {}
        self.app_metadata = {}
        self.aud = "authenticated"
        self.role = "authenticated"

    def __getitem__(self, item):
        if item == "id":
            return self.id
        if item == "email":
            return self.email
        if item == "user_metadata":
            return self.user_metadata
        if item in self.user_metadata:
            return self.user_metadata[item]
        return getattr(self, item, None)

    def get(self, item, default=None):
        try:
            val = self[item]
            return val if val is not None else default
        except Exception:
            return default

    def __contains__(self, item):
        return hasattr(self, item) or (item in self.user_metadata)

    def __str__(self):
        return f"ZyphraUser(id={self.id}, email={self.email})"

    def __repr__(self):
        return self.__str__()

def create_session_token(user_id: str, email: str = "", name: str = "", duration_seconds: int = ONE_YEAR_SECONDS) -> str:
    """Create a high-durability JWT token valid for 1 year (365 days)."""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "user_id": str(user_id),
        "email": str(email or ""),
        "name": str(name or ""),
        "iat": now,
        "exp": now + duration_seconds,
        "iss": "zyphra"
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")

def verify_zyphra_token(token: str, allow_expired_grace: bool = False) -> Optional[dict]:
    """
    Decodes and validates a Zyphra JWT token.
    If allow_expired_grace is True, allows tokens expired within the last 90 days.
    """
    if not token or not isinstance(token, str):
        return None
    token = token.strip()
    try:
        if allow_expired_grace:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], options={"verify_exp": False})
            now = int(time.time())
            exp = payload.get("exp", 0)
            # 90-day grace period after expiration
            if exp and (now - exp) > (90 * 24 * 3600):
                return None
            return payload
        else:
            return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except Exception:
        return None

def get_current_user(
    request: Request = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
):
    """
    Verifies the user identity via:
    1. Bearer Token in Authorization header
    2. Cookie 'zyphra_token'
    3. Query parameter 'token'
    Supports:
    - Zyphra 1-Year JWT tokens (signed with JWT_SECRET, valid for 365 days)
    - Supabase Auth JWT tokens (verified via Supabase API)
    """
    token = None
    if credentials and credentials.credentials:
        token = credentials.credentials.strip()
    elif request is not None:
        token = request.cookies.get("zyphra_token")
        if not token:
            token = request.query_params.get("token")
        if token:
            token = token.strip()

    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated. Please log in.")

    # 1. First check if it's a Zyphra 1-year HS256 token
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        uid = payload.get("user_id") or payload.get("sub")
        if uid:
            return ZyphraUser(
                uid=uid,
                uemail=payload.get("email", ""),
                metadata={"full_name": payload.get("name", ""), "provider": "google"}
            )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired. Please refresh session or log in again.")
    except Exception:
        # Not a Zyphra HS256 token, try Supabase
        pass

    # 2. Fallback to Supabase auth
    try:
        user = supabase.auth.get_user(token)
        if not user or not user.user:
            raise HTTPException(status_code=401, detail="Invalid or expired token. Please log in again.")
        return user.user
    except HTTPException:
        raise
    except Exception as e:
        print(f"[AUTH ERROR] Token Verification Failed: {str(e)}")
        raise HTTPException(status_code=401, detail="Authentication failed. Please log in.")
