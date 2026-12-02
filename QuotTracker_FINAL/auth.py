"""Application authentication and request protections."""

import hmac
import json
import os
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException, Request


ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ADDITIONAL_ACCOUNTS_SETTING = os.getenv("ADDITIONAL_ACCOUNTS", "").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
APP_ENV = os.getenv("APP_ENV", "development").lower()
COOKIE_SECURE = os.getenv(
    "COOKIE_SECURE", "true" if APP_ENV == "production" else "false"
).lower() == "true"
SESSION_MAX_AGE = 60 * 60 * 8

if len(SESSION_SECRET) < 32:
    raise RuntimeError("SESSION_SECRET must be set to at least 32 characters.")
if SESSION_SECRET.lower().startswith("replace-with-"):
    raise RuntimeError("SESSION_SECRET must not use the example placeholder.")
if not ADMIN_USERNAME or len(ADMIN_USERNAME) > 128:
    raise RuntimeError("ADMIN_USERNAME must be set and no longer than 128 characters.")
if len(ADMIN_PASSWORD) < 14:
    raise RuntimeError("ADMIN_PASSWORD must be set to at least 14 characters.")
if ADMIN_PASSWORD.lower().startswith("replace-with-"):
    raise RuntimeError("ADMIN_PASSWORD must not use the example placeholder.")
if APP_ENV == "production" and not COOKIE_SECURE:
    raise RuntimeError("COOKIE_SECURE=true is required when APP_ENV=production.")


ADDITIONAL_ACCOUNTS: dict[str, str] = {}
if ADDITIONAL_ACCOUNTS_SETTING:
    try:
        parsed_accounts = json.loads(ADDITIONAL_ACCOUNTS_SETTING)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ADDITIONAL_ACCOUNTS must be a JSON object.") from exc
    if not isinstance(parsed_accounts, dict):
        raise RuntimeError("ADDITIONAL_ACCOUNTS must be a JSON object.")
    for username, password in parsed_accounts.items():
        if not isinstance(username, str) or not isinstance(password, str):
            raise RuntimeError("ADDITIONAL_ACCOUNTS usernames and passwords must be strings.")
        if not username or len(username) > 128:
            raise RuntimeError("ADDITIONAL_ACCOUNTS usernames must be 1-128 characters.")
        if len(password) < 14:
            raise RuntimeError("ADDITIONAL_ACCOUNTS passwords must be at least 14 characters.")
        ADDITIONAL_ACCOUNTS[username] = password


def credentials_match(username: str, password: str) -> bool:
    username_matches = hmac.compare_digest(
        username.encode("utf-8"), ADMIN_USERNAME.encode("utf-8")
    )
    password_matches = hmac.compare_digest(
        password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    )
    if username_matches and password_matches:
        return True

    for account_username, account_password in ADDITIONAL_ACCOUNTS.items():
        account_username_matches = hmac.compare_digest(
            username.encode("utf-8"), account_username.encode("utf-8")
        )
        account_password_matches = hmac.compare_digest(
            password.encode("utf-8"), account_password.encode("utf-8")
        )
        if account_username_matches and account_password_matches:
            return True
    return False


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def require_authenticated(request: Request) -> str:
    if not request.session.get("authenticated"):
        raise HTTPException(status_code=401, detail="Authentication required")
    username = request.session.get("username")
    if not isinstance(username, str) or not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    return username


def require_csrf(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        host = request.headers.get("host", "").lower()
        if not parsed.netloc or parsed.netloc.lower() != host:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    supplied = request.headers.get("x-csrf-token", "")
    expected = request.session.get("csrf_token", "")
    if not supplied or not expected or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
