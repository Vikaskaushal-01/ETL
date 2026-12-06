import logging
import os
import re
import secrets
import time
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel
from sqlalchemy.orm import Session
from backend.database.mysql import get_db
from backend.database.models import User
from backend.core.security import (
    DEFAULT_ADMIN_EMAIL, create_token, hash_password, is_password_hashed,
    is_production, verify_password, verify_token
)

router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger("etl_auth")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 4
RESET_CODE_TTL_SECONDS = 15 * 60
MAX_RESET_ATTEMPTS = 5
# Accounts created by the removed demo social sign-in carry this marker instead of a password hash,
# so they can never be signed into with a password.
SOCIAL_PASSWORD_MARKER = "!social:"
# Never used for the seeded administrator on a production (publicly reachable) server
WEAK_ADMIN_PASSWORDS = {"admin", "password", "changeme", "123456"}


class LoginRequest(BaseModel):
    username: str
    password: str

class SignupRequest(BaseModel):
    email: str
    password: str

class ForgotPasswordRequest(BaseModel):
    email: str

class VerifyResetCodeRequest(BaseModel):
    email: str
    code: str

class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str


def seed_default_admin(db: Session):
    """Creates the default administrator account when the users table is empty."""
    if db.query(User).count() == 0:
        admin_password = os.getenv("DEFAULT_ADMIN_PASSWORD") or "admin"
        if is_production() and (admin_password.lower() in WEAK_ADMIN_PASSWORDS or len(admin_password) < 12):
            logger.error("Administrator not created: set DEFAULT_ADMIN_PASSWORD to a strong password "
                         "(12+ characters) to seed %s on this production server.", DEFAULT_ADMIN_EMAIL)
            return
        db.add(User(email=DEFAULT_ADMIN_EMAIL, password=hash_password(admin_password)))
        db.commit()


def _session_payload(email: str, display_name: str = None) -> dict:
    return {
        "status": "Success",
        "message": "Authentication successful",
        "token": create_token(email),
        "user": {
            "username": email,
            "email": email,
            "display_name": display_name or email.split("@")[0],
            "role": "Administrator" if email == DEFAULT_ADMIN_EMAIL else "Data Engineer"
        }
    }


def _check_reset_code(db: Session, user: User, code: str) -> bool:
    """
    Reset codes are stored as '<code>:<expiry epoch>:<failed attempts>'. A code is invalidated
    after MAX_RESET_ATTEMPTS wrong guesses so the 6-digit space cannot be brute forced.
    """
    parts = (user.reset_code or "").split(":")
    if len(parts) != 3:
        return False
    stored_code, expiry, attempts = parts
    try:
        expired = time.time() > float(expiry)
        attempts = int(attempts)
    except ValueError:
        return False
    if expired or attempts >= MAX_RESET_ATTEMPTS:
        return False
    if secrets.compare_digest(stored_code, code):
        return True
    user.reset_code = f"{stored_code}:{expiry}:{attempts + 1}"
    db.commit()
    return False


@router.post("/signup")
def signup(req: SignupRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    password = req.password.strip()

    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")

    existing_user = db.query(User).filter(User.email == email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    db.add(User(email=email, password=hash_password(password)))
    db.commit()

    return {
        "status": "Success",
        "message": "User registered successfully"
    }


@router.post("/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    email = req.username.strip().lower()
    password = req.password.strip()

    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    seed_default_admin(db)

    user = db.query(User).filter(User.email == email).first()
    if not user or user.password.startswith(SOCIAL_PASSWORD_MARKER) or not verify_password(password, user.password):
        raise HTTPException(status_code=401, detail="Authentication failed. Invalid email or password.")

    # Transparently upgrade legacy plaintext passwords to salted hashes
    if not is_password_hashed(user.password):
        user.password = hash_password(password)
        db.commit()

    return _session_payload(user.email)


@router.get("/me")
def get_current_user(authorization: Optional[str] = Header(None)):
    token = authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else None
    email = verify_token(token)
    if not email:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return {"email": email, "role": "Administrator" if email == DEFAULT_ADMIN_EMAIL else "Data Engineer"}


@router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()

    # There is no mail service; in production a code that nobody can receive would be misleading
    if is_production():
        raise HTTPException(status_code=503, detail="Password reset by email is not configured on this server. Ask an administrator to reset your password.")

    seed_default_admin(db)

    user = db.query(User).filter(User.email == email).first()
    if not user or user.password.startswith(SOCIAL_PASSWORD_MARKER):
        raise HTTPException(status_code=404, detail="No account found with this email address.")

    code = "".join(secrets.choice("0123456789") for _ in range(6))
    user.reset_code = f"{code}:{time.time() + RESET_CODE_TTL_SECONDS}:0"
    db.commit()

    # No mail server is wired up, so outside production the code is returned to the UI directly
    return {
        "status": "Success",
        "message": "Verification code generated",
        "demo_code": code
    }


@router.post("/verify-reset-code")
def verify_reset_code(req: VerifyResetCodeRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    code = req.code.strip()

    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    if not _check_reset_code(db, user, code):
        raise HTTPException(status_code=400, detail="Invalid or expired verification code.")

    return {
        "status": "Success",
        "message": "Verification code is valid"
    }


@router.post("/reset-password")
def reset_password(req: ResetPasswordRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    code = req.code.strip()
    new_password = req.new_password.strip()

    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")

    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    if not _check_reset_code(db, user, code):
        raise HTTPException(status_code=400, detail="Invalid or expired verification code.")

    user.password = hash_password(new_password)
    user.reset_code = None
    db.commit()

    return {
        "status": "Success",
        "message": "Password updated successfully"
    }


# --- Account self-service (require a valid session token) ---

def require_session_email(authorization: Optional[str] = Header(None)) -> str:
    token = authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else None
    email = verify_token(token)
    if not email:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return email


class ProfileUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    date_of_birth: Optional[str] = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ApiKeyCreateRequest(BaseModel):
    name: str
    environment: str = "Production"


def _get_user(db: Session, email: str) -> User:
    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    return user


@router.get("/profile")
def get_profile(email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    user = _get_user(db, email)
    return {
        "email": user.email,
        "display_name": user.display_name or email.split("@")[0],
        "date_of_birth": user.date_of_birth,
        "role": "Administrator" if email == DEFAULT_ADMIN_EMAIL else "Data Engineer",
        "sign_in_method": "social" if user.password.startswith(SOCIAL_PASSWORD_MARKER) else "password",
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


@router.put("/profile")
def update_profile(req: ProfileUpdateRequest, email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    user = _get_user(db, email)
    if req.display_name is not None:
        name = req.display_name.strip()
        if not name or len(name) > 100:
            raise HTTPException(status_code=400, detail="Display name must be 1-100 characters.")
        user.display_name = name
    if req.date_of_birth is not None:
        dob = req.date_of_birth.strip()
        if dob and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob):
            raise HTTPException(status_code=400, detail="Date of birth must be YYYY-MM-DD.")
        user.date_of_birth = dob or None
    db.commit()
    return get_profile(email, db)


@router.post("/change-password")
def change_password(req: ChangePasswordRequest, email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    user = _get_user(db, email)
    if user.password.startswith(SOCIAL_PASSWORD_MARKER):
        raise HTTPException(status_code=400, detail="This account signs in through a social provider and has no password.")
    if not verify_password(req.current_password.strip(), user.password):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    new_password = req.new_password.strip()
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    user.password = hash_password(new_password)
    db.commit()
    return {"status": "Success", "message": "Password updated successfully"}


def _serialize_key(key) -> dict:
    return {
        "id": key.id,
        "name": key.name,
        "environment": key.environment,
        "key_preview": f"{key.key_prefix}…",
        "created_at": key.created_at.isoformat() if key.created_at else None,
        "last_used_at": key.last_used_at.isoformat() if key.last_used_at else None,
        "request_count": key.request_count or 0,
    }


@router.get("/api-keys")
def list_api_keys(email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    from backend.database.models import ApiKey
    keys = db.query(ApiKey).filter(ApiKey.user_email == email, ApiKey.revoked == False).order_by(ApiKey.created_at.desc()).all()  # noqa: E712
    return [_serialize_key(k) for k in keys]


@router.post("/api-keys")
def create_api_key(req: ApiKeyCreateRequest, email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    """Creates a key. The full secret is returned only in this response; only its hash is stored."""
    from backend.database.models import ApiKey
    from backend.core.security import generate_api_key, hash_api_key
    name = req.name.strip()
    if not name or len(name) > 100:
        raise HTTPException(status_code=400, detail="Key name must be 1-100 characters.")
    if req.environment not in ("Production", "Staging", "Development"):
        raise HTTPException(status_code=400, detail="Environment must be Production, Staging or Development.")
    secret = generate_api_key()
    key = ApiKey(user_email=email, name=name, environment=req.environment, key_prefix=secret[:12], key_hash=hash_api_key(secret), request_count=0)
    db.add(key)
    db.commit()
    db.refresh(key)
    return {**_serialize_key(key), "secret": secret}


@router.delete("/api-keys/{key_id}")
def revoke_api_key(key_id: int, email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    from backend.database.models import ApiKey
    key = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.user_email == email).first()
    if not key:
        raise HTTPException(status_code=404, detail="API key not found.")
    key.revoked = True
    db.commit()
    # the request middleware caches key lookups; this process forgets the key at once
    import sys
    main_module = sys.modules.get("backend.main")
    if main_module is not None and hasattr(main_module, "_api_key_cache"):
        with main_module._api_key_lock:
            main_module._api_key_cache.pop(key.key_hash, None)
    return {"status": "Success", "message": f"API key '{key.name}' revoked"}


# --- Run notifications (webhook) ---------------------------------------------

class NotificationSettings(BaseModel):
    webhook_url: Optional[str] = None
    notify_on: str = "all"


def _notification_payload(user: User) -> dict:
    return {"webhook_url": user.webhook_url or "", "notify_on": user.notify_on or "all"}


def _checked_webhook(url: Optional[str]) -> Optional[str]:
    from backend.core.security import validate_public_url
    url = (url or "").strip()
    if not url:
        return None
    if len(url) > 1000:
        raise HTTPException(status_code=400, detail="The webhook URL is too long.")
    try:
        validate_public_url(url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return url


@router.get("/notifications")
def get_notifications(email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    return _notification_payload(_get_user(db, email))


@router.put("/notifications")
def update_notifications(req: NotificationSettings, email: str = Depends(require_session_email), db: Session = Depends(get_db)):
    if req.notify_on not in ("all", "failures"):
        raise HTTPException(status_code=400, detail="notify_on must be 'all' or 'failures'.")
    user = _get_user(db, email)
    user.webhook_url = _checked_webhook(req.webhook_url)
    user.notify_on = req.notify_on
    db.commit()
    return _notification_payload(user)


@router.post("/notifications/test")
def test_notifications(req: NotificationSettings, email: str = Depends(require_session_email)):
    """Sends a sample message to the given (not yet saved) webhook URL."""
    from backend.core.notify import send
    url = _checked_webhook(req.webhook_url)
    if not url:
        raise HTTPException(status_code=400, detail="Enter a webhook URL first.")
    ok, detail = send(url, {
        "batch_id": "batch_test0000", "filename": "sample_sales.csv", "status": "Success",
        "rows": 1200, "rows_loaded": 1188, "rows_rejected": 12, "quality_before": 91.4, "quality_after": 99.2,
        "execution_time": 14.2, "error": None,
    })
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    return {"status": "Success", "detail": detail}
