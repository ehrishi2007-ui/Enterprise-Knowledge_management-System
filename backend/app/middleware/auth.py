from fastapi import Depends, HTTPException, Request, Query, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt, JWTError
from app.config import settings
from app.dependencies import get_supabase_client
from app.services.audit_service import actor_fields, log_audit_event
import uuid
from typing import Optional

security = HTTPBearer(auto_error=False)


def _audit_auth_event(
    supabase,
    event_type: str,
    reason: str,
    user: Optional[dict] = None,
    resource_type: str = "auth",
    resource_name: Optional[str] = None,
) -> None:
    try:
        client = supabase if supabase is not None else get_supabase_client()
        actor_id, actor_role, actor_label = actor_fields(user)
        log_audit_event(
            client,
            event_type=event_type,
            actor_id=actor_id,
            actor_role=actor_role,
            actor_label=actor_label,
            resource_type=resource_type,
            resource_name=resource_name,
            reason=reason,
        )
    except Exception:
        pass


def verify_token(
    token: str,
    supabase=None,
    resource_name: Optional[str] = None,
) -> dict:
    """Decodes and verifies a Supabase JWT."""
    try:
        payload = jwt.decode(
            token,
            settings.SUPABASE_JWT_SECRET,
            algorithms=["HS256"],
            options={"verify_aud": False}
        )
        return payload
    except JWTError as e:
        _audit_auth_event(
            supabase,
            "auth_rejected",
            "invalid_or_expired_token",
            resource_name=resource_name,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired token: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )


def get_user_from_raw_token(
    token: str,
    supabase=None,
    resource_name: Optional[str] = None,
) -> dict:
    """Helper to authenticate and load user profile given a raw token string."""
    if not token:
        _audit_auth_event(supabase, "auth_rejected", "missing_credentials", resource_name=resource_name)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Development demo token support (supports admin, lecturer, student, employee, staff, etc.)
    if settings.ENVIRONMENT == "development" and token.startswith("demo-token"):
        token_lower = token.lower()
        if "admin" in token_lower:
            return {
                "id": "00000000-0000-0000-0000-000000000001",
                "email": "admin@hitam.edu.in",
                "role": "admin",
                "department": "Operations",
                "display_name": "Rachel Collins (Admin)",
                "is_active": True
            }
        elif "lecturer" in token_lower or "faculty" in token_lower:
            return {
                "id": "d946a8cb-c9d6-42ef-bbd1-15fb67dffcf7",
                "email": "lecturer@hitam.edu.in",
                "role": "lecturer",
                "department": "Computer Science",
                "display_name": "Dr. Marcus Vance",
                "is_active": True
            }
        elif "student" in token_lower:
            return {
                "id": "deee83ee-5369-4464-862b-7366c5f74b70",
                "email": "student@hitam.edu.in",
                "role": "student",
                "department": "Engineering",
                "display_name": "Jordan Lee",
                "is_active": True
            }
        else: # Default employee / staff
            return {
                "id": "00000000-0000-0000-0000-000000000002",
                "email": "employee@hitam.edu.in",
                "role": "employee",
                "department": "Engineering",
                "display_name": "Alex Morgan",
                "is_active": True
            }

    payload = verify_token(token, supabase=supabase, resource_name=resource_name)
    
    user_id_str = payload.get("sub")
    if not user_id_str:
        _audit_auth_event(supabase, "auth_rejected", "missing_sub", resource_name=resource_name)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject (sub)",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    try:
        user_id = uuid.UUID(user_id_str)
    except ValueError:
        _audit_auth_event(supabase, "auth_rejected", "invalid_user_id", resource_name=resource_name)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user ID format in token",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
    supabase = supabase if supabase is not None else get_supabase_client()
    response = supabase.table("profiles").select("*").eq("id", str(user_id)).execute()
    
    if not response.data:
        user_meta = payload.get("user_metadata", {})
        display_name = user_meta.get("display_name") or user_meta.get("full_name") or (payload.get("email", "").split("@")[0] if payload.get("email") else "User")
        user = {
            "id": str(user_id),
            "display_name": display_name,
            "role": user_meta.get("role", "employee"),
            "department": user_meta.get("department", "General"),
            "is_active": True
        }
        try:
            supabase.table("profiles").insert(user).execute()
        except Exception:
            pass
    else:
        user = response.data[0]
    
    if not user.get("is_active", True):
        _audit_auth_event(
            supabase,
            "access_denied",
            "inactive_account",
            user={
                "id": str(user_id),
                "email": payload.get("email") or user.get("email"),
                "role": user.get("role", "employee"),
                "display_name": user.get("display_name", ""),
            },
            resource_type="auth",
            resource_name=resource_name,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )
        
    return {
        "id": str(user_id),
        "email": payload.get("email") or user.get("email"),
        "role": user.get("role", "employee"),
        "department": user.get("department"),
        "display_name": user.get("display_name", ""),
        "is_active": user.get("is_active", True)
    }

def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    supabase = Depends(get_supabase_client),
) -> dict:
    """Extracts token from Authorization header and retrieves user profile."""
    if not credentials or not credentials.credentials:
        _audit_auth_event(
            supabase,
            "auth_rejected",
            "missing_credentials",
            resource_name=request.url.path,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return get_user_from_raw_token(
        credentials.credentials,
        supabase=supabase,
        resource_name=request.url.path,
    )

def get_current_user_flexible(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    token: Optional[str] = Query(None),
    supabase = Depends(get_supabase_client),
) -> dict:
    """Extracts token from either Authorization header or ?token= query param (for iframes/direct file streams)."""
    raw_token = None
    if credentials and credentials.credentials:
        raw_token = credentials.credentials
    elif token:
        raw_token = token
    elif "authorization" in request.headers:
        auth_header = request.headers.get("authorization")
        if auth_header.startswith("Bearer "):
            raw_token = auth_header[7:].strip()
            
    if not raw_token:
        # Development fallback: allow demo token in development if query param or header demo
        if settings.ENVIRONMENT == "development":
            raw_token = "demo-token-employee"
        else:
            _audit_auth_event(
                supabase,
                "auth_rejected",
                "missing_credentials",
                resource_name=request.url.path,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated for file access",
                headers={"WWW-Authenticate": "Bearer"},
            )
            
    return get_user_from_raw_token(
        raw_token,
        supabase=supabase,
        resource_name=request.url.path,
    )

def require_admin(
    request: Request,
    current_user: dict = Depends(get_current_user),
    supabase = Depends(get_supabase_client),
) -> dict:
    """Requires the user to have the 'admin' role."""
    if current_user.get("role") != "admin":
        _audit_auth_event(
            supabase,
            "access_denied",
            "admin_required",
            user=current_user,
            resource_type="endpoint",
            resource_name=request.url.path,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return current_user

def require_upload_permission(
    request: Request,
    current_user: dict = Depends(get_current_user),
    supabase = Depends(get_supabase_client)
) -> dict:
    """Requires the user to either be an admin or have can_upload permission."""
    user_role = current_user.get("role", "employee")
    if user_role == "admin":
        return current_user
        
    try:
        import json
        resp = supabase.table("settings").select("value").eq("key", "custom_roles_and_permissions").execute()
        if resp.data and resp.data[0].get("value"):
            roles = json.loads(resp.data[0]["value"])
            for r in roles:
                if r.get("role_name") == user_role and r.get("can_upload"):
                    return current_user
    except Exception:
        pass
        
    # Default built-in permission fallback: lecturer and staff have upload rights by default
    if user_role in ["lecturer", "staff"]:
        return current_user
        
    _audit_auth_event(
        supabase,
        "access_denied",
        "upload_permission_required",
        user=current_user,
        resource_type="endpoint",
        resource_name=request.url.path,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Upload privileges required. Your role ('{user_role}') does not have permission to upload documents.",
    )
