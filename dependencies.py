import os
import time
import jwt
from typing import Optional
from fastapi import Depends, HTTPException, status, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from backend.supabase_client import supabase

security = HTTPBearer(auto_error=False)

JWT_SECRET = (
    os.environ.get("JWT_SECRET")
    or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("GOOGLE_CLIENT_SECRET")
    or "zyphra-labs-auth-secret-key-2026"
)

SIX_MONTHS_SECONDS = 180 * 24 * 3600  # 180 days = 15,552,000s (~6 months)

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

def create_session_token(user_id: str, email: str = "", name: str = "") -> str:
    """Create a high-durability JWT token valid for 6 months (180 days)."""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "user_id": str(user_id),
        "email": str(email or ""),
        "name": str(name or ""),
        "iat": now,
        "exp": now + SIX_MONTHS_SECONDS,
        "iss": "zyphra"
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")

def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    """
    Verifies the Bearer Token.
    Supports:
    1. Zyphra 6-month JWT tokens (signed with JWT_SECRET, valid for 180 days)
    2. Supabase Auth JWT tokens (verified via Supabase API)
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Not authenticated. Please log in.")

    token = credentials.credentials.strip()

    # 1. First check if it's a Zyphra 6-month token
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
        raise HTTPException(status_code=401, detail="Session expired (6-month token expired). Please log in again.")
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
