from fastapi import Depends, HTTPException, status, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from backend.supabase_client import supabase

from typing import Optional

security = HTTPBearer(auto_error=False)

def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    """
    Verifies the Bearer Token from Supabase Auth.
    Returns 401 if no valid token is provided — login is always required.
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Not authenticated. Please log in.")

    token = credentials.credentials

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
