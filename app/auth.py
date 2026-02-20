# app/auth.py

"""
Supabase JWT authentication dependency for STPA Backend.
Mirrors the pattern used in FMEA and project-level backends.
"""

from fastapi import Header, HTTPException
from app.config import settings


async def verify_supabase_token(authorization: str = Header(None)) -> dict:
    """
    Verify Supabase JWT token from Authorization header.

    Returns:
        dict: {"id": "supabase_user_id", "email": "user@example.com"}
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header missing")

    try:
        scheme, token = authorization.split()
        if scheme.lower() != "bearer":
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication scheme. Use 'Bearer <token>'",
            )
    except ValueError:
        raise HTTPException(
            status_code=401, detail="Invalid authorization header format"
        )

    try:
        from supabase import create_client

        supabase = create_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY)
        response = supabase.auth.get_user(token)

        if not response or not response.user:
            raise HTTPException(status_code=401, detail="Invalid or expired token")

        return {
            "id": response.user.id,
            "email": response.user.email,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=401, detail=f"Token verification failed: {str(e)}"
        )
