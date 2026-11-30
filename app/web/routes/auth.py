"""Sign-in, sign-out, and the signed-in person's password."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.formatting import utcnow
from app.forms import parse_account_password, parse_email
from app.models import User
from app.security import (
    clear_login_failure,
    ensure_csrf,
    hash_password,
    login_blocked,
    password_matches,
    record_login_failure,
    safe_next,
)
from app.web.deps import current_user, get_db, go, posted, require_user
from app.web.rendering import render

router = APIRouter()
EMAIL_COOKIE = "daybook_email"


def _remembered_email(request: Request) -> str:
    raw = str(request.cookies.get(EMAIL_COOKIE) or "").strip().lower()
    email, error = parse_email(raw, required=False)
    if error or not email or len(email) > 254:
        return ""
    return email


def _remember_email(response, request: Request, email: str, remember: bool):
    secure = bool(request.app.state.settings.secure_cookies)
    if remember and email:
        response.set_cookie(
            EMAIL_COOKIE,
            email,
            max_age=400 * 24 * 60 * 60,
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/",
        )
    else:
        response.delete_cookie(EMAIL_COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
    return response


@router.get("/login")
def login_form(request: Request, db: Session = Depends(get_db)):
    if current_user(request, db) is not None:
        return go(safe_next(request.query_params.get("next")))
    ensure_csrf(request)
    email = _remembered_email(request)
    return render(
        request,
        db,
        "login.html",
        email=email,
        error="",
        remember_email=True,
        next_url=safe_next(request.query_params.get("next")),
    )


@router.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await posted(request)
    email, email_error = parse_email(str(form.get("email") or ""), required=True)
    password = str(form.get("password") or "")
    next_url = safe_next(str(form.get("next") or request.query_params.get("next") or ""))
    if email_error or login_blocked(email or str(form.get("email") or "")):
        if email and login_blocked(email):
            error = "Too many sign-in attempts. Wait a few minutes and try again."
        elif email_error and not email:
            error = "Enter the email and password on the account."
        else:
            record_login_failure(email or "unknown")
            error = "Those credentials do not match."
        return render(
            request,
            db,
            "login.html",
            status_code=400,
            email=email,
            error=error,
            remember_email=_wants_remember(form),
            next_url=next_url,
        )
    user = db.scalars(select(User).where(User.email == email)).first()
    stored = user.password_hash if user is not None and user.active else None
    if not password_matches(password, stored) or user is None:
        record_login_failure(email)
        return render(
            request,
            db,
            "login.html",
            status_code=400,
            email=email,
            error="Those credentials do not match.",
            remember_email=_wants_remember(form),
            next_url=next_url,
        )
    clear_login_failure(email)
    user.last_login_at = utcnow()
    request.session.clear()
    request.session["uid"] = user.id
    ensure_csrf(request)
    return _remember_email(go(next_url), request, email, _wants_remember(form))


def _wants_remember(form) -> bool:
    return str(form.get("remember_email") or "") in {"1", "on", "true"}


@router.post("/logout")
async def logout(request: Request, db: Session = Depends(get_db)):
    """Sign out even when the phone drops the hidden token.

    The drawer sits in a transformed panel. The first tap on an iPhone can
    post the form without that field, and rejecting it left the person signed
    in on an error page. The next tap then worked. Signing out is the whole
    effect either way.
    """
    try:
        await request.form(max_files=0, max_fields=8, max_part_size=8 * 1024)
    except Exception:
        pass
    request.session.clear()
    return go("/login")


@router.get("/account")
def account_form(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    return render(request, db, "account.html", error="")


@router.post("/account")
async def account_submit(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    form = await posted(request)
    new_password, error = parse_account_password(form)
    if error or new_password is None:
        return render(request, db, "account.html", status_code=400, error=error or "Check the password.")
    if not password_matches(str(form.get("current_password") or ""), user.password_hash):
        return render(request, db, "account.html", status_code=400, error="The current password does not match.")
    user.password_hash = hash_password(new_password)
    user.updated_at = utcnow()
    from app.web.deps import flash

    flash(request, "Password updated.")
    return go("/account")
