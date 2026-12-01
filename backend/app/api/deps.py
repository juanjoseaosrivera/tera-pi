"""Dependencias compartidas por los endpoints."""

import hmac
from typing import Annotated

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import User, VoiceSession, utcnow
from app.db.session import get_db
from app.services.auth_tokens import SESSION_COOKIE, resolve_session

DbSession = Annotated[Session, Depends(get_db)]
SessionCookie = Annotated[str | None, Cookie(alias=SESSION_COOKIE)]


def get_current_user(
    db: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    session_token: SessionCookie = None,
    x_dev_user_email: Annotated[str | None, Header()] = None,
    x_dev_token: Annotated[str | None, Header()] = None,
) -> User:
    """El usuario de la cookie de sesión (ADR-004).

    Sin cookie y con ALLOW_DEV_AUTH=true, se usa el login de prueba (hasta SSA-24).
    """
    if session_token:
        user = resolve_session(db, session_token)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sesión caducada")
        return user
    if settings.allow_dev_auth and x_dev_user_email:
        return _dev_user(db, settings, x_dev_user_email, x_dev_token)
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Inicia sesión")


def _dev_user(
    db: Session, settings: Settings, x_dev_user_email: str, x_dev_token: str | None
) -> User:
    """TEMPORAL hasta SSA-24: login de prueba con la cabecera X-Dev-User-Email.

    Lo crea si no existe. Si DEV_AUTH_TOKEN tiene valor, exige además la cabecera X-Dev-Token,
    y si DEV_AUTH_ALLOWED_EMAILS tiene valor, solo acepta esos emails. El usuario se da por
    verificado: la lista de emails ya dice que es de confianza. Nunca con usuarios reales.
    """
    # Un DEV_AUTH_TOKEN vacío (como en el .env local) equivale a no exigir token.
    expected = settings.dev_auth_token.get_secret_value() if settings.dev_auth_token else ""
    if expected:
        if not x_dev_token or not hmac.compare_digest(x_dev_token, expected):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token no válido")

    email = x_dev_user_email.strip().lower()
    allowed = settings.dev_auth_allowed_email_set
    if allowed and email not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Usuario no autorizado")

    display_name = settings.dev_auth_display_name.strip()[:80]
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(
            email=email,
            display_name=display_name or email.split("@")[0].capitalize(),
            is_adult_confirmed=True,
            email_verified_at=utcnow(),
        )
        db.add(user)
        db.commit()
    elif display_name and user.display_name != display_name:
        # Permite corregir el nombre de un usuario que ya existía, cambiando solo el .env.
        user.display_name = display_name
        db.commit()
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()
        db.commit()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_verified_user(user: CurrentUser) -> User:
    """Sin email verificado no se puede empezar una sesión de voz (ADR-004, regla 7)."""
    if user.email_verified_at is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verifica tu email para empezar una sesión",
        )
    return user


VerifiedUser = Annotated[User, Depends(get_verified_user)]


def load_session(db: Session, session_id: str) -> VoiceSession:
    """Busca la sesión de voz a partir del session_id que envía el agente.

    Nunca confiamos en un user_id que llegue de fuera (ADR-002, regla 4): el usuario se
    obtiene siempre de la sesión.
    """
    session = db.get(VoiceSession, session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sesión no encontrada")
    return session
