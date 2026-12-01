"""Sesiones con cookie y tokens de un solo uso (ADR-004, reglas 1, 4, 5, 7 y 8).

En la base de datos solo se guarda el SHA-256 de cada token: un volcado de las tablas no
sirve para entrar ni para usar un enlace.
"""

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import AuthSession, AuthToken, User, utcnow

SESSION_COOKIE = "__Host-tera_sesion"
SESSION_ABSOLUTE = timedelta(days=30)
SESSION_IDLE = timedelta(days=14)
# last_seen_at se escribe como mucho una vez por hora: menos escrituras por petición.
SESSION_RENEW_EVERY = timedelta(hours=1)

VERIFY_EMAIL_TTL = timedelta(hours=24)
RESET_PASSWORD_TTL = timedelta(minutes=30)
# Enlaces que se pueden pedir por hora y por cuenta (reglas 7 y 8).
MAX_TOKENS_PER_HOUR = 3


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- Sesiones -----------------------------------------------------------------


def create_session(db: Session, user: User) -> str:
    """Crea una sesión nueva y devuelve el token para la cookie.

    Siempre un token nuevo al entrar: nadie puede fijar una sesión de antemano.
    """
    token = new_token()
    now = utcnow()
    db.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_token(token),
            created_at=now,
            last_seen_at=now,
            reauth_at=now,
            expires_at=now + SESSION_ABSOLUTE,
        )
    )
    return token


def resolve_session(db: Session, token: str) -> User | None:
    """Devuelve el usuario de la sesión, o None si no existe o ha caducado.

    Una sesión caducada se borra al momento.
    """
    session = db.scalar(select(AuthSession).where(AuthSession.token_hash == hash_token(token)))
    if session is None:
        return None
    now = utcnow()
    if now >= session.expires_at or now - session.last_seen_at >= SESSION_IDLE:
        db.delete(session)
        db.commit()
        return None
    if now - session.last_seen_at >= SESSION_RENEW_EVERY:
        session.last_seen_at = now
        db.commit()
    return db.get(User, session.user_id)


def delete_session(db: Session, token: str) -> None:
    db.execute(delete(AuthSession).where(AuthSession.token_hash == hash_token(token)))


def delete_all_sessions(db: Session, user: User) -> None:
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))


# --- Tokens de los emails -----------------------------------------------------


def invalidate_tokens(db: Session, user: User, kind: str) -> None:
    """Los tokens de ese tipo que el usuario no ha usado dejan de valer."""
    db.execute(
        update(AuthToken)
        .where(AuthToken.user_id == user.id, AuthToken.kind == kind, AuthToken.used_at.is_(None))
        .values(used_at=utcnow())
    )


def issue_token(db: Session, user: User, kind: str, ttl: timedelta) -> str:
    """Crea un token de un solo uso y devuelve su valor para el enlace.

    Solo vale el último enlace enviado: los anteriores del mismo tipo dejan de valer.
    """
    now = utcnow()
    invalidate_tokens(db, user, kind)
    token = new_token()
    db.add(
        AuthToken(
            user_id=user.id,
            kind=kind,
            token_hash=hash_token(token),
            created_at=now,
            expires_at=now + ttl,
        )
    )
    return token


def peek_token(db: Session, token: str, kind: str) -> User | None:
    """Como consume_token, pero sin gastar el token.

    Sirve para comprobar la contraseña nueva antes de gastar el enlace: si no cumple las
    reglas, la persona puede probar otra con el mismo enlace.
    """
    user_id = db.scalar(
        select(AuthToken.user_id).where(
            AuthToken.token_hash == hash_token(token),
            AuthToken.kind == kind,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > utcnow(),
        )
    )
    return db.get(User, user_id) if user_id else None


def consume_token(db: Session, token: str, kind: str) -> User | None:
    """Marca el token como usado y devuelve su usuario, o None si no vale.

    Un token no vale si no existe, es de otro tipo, ya se usó o ha caducado. El UPDATE
    condicionado evita que dos peticiones a la vez usen el mismo token.
    """
    now = utcnow()
    token_hash = hash_token(token)
    used = db.execute(
        update(AuthToken)
        .where(
            AuthToken.token_hash == token_hash,
            AuthToken.kind == kind,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > now,
        )
        .values(used_at=now)
    )
    if used.rowcount != 1:
        return None
    user_id = db.scalar(select(AuthToken.user_id).where(AuthToken.token_hash == token_hash))
    return db.get(User, user_id)


def tokens_in_last_hour(db: Session, user: User, kind: str) -> int:
    since = utcnow() - timedelta(hours=1)
    return db.scalar(
        select(func.count())
        .select_from(AuthToken)
        .where(AuthToken.user_id == user.id, AuthToken.kind == kind, AuthToken.created_at > since)
    )


# --- Limpieza -----------------------------------------------------------------


def purge_expired(db: Session, now: datetime | None = None) -> tuple[int, int]:
    """Borra las sesiones caducadas y los tokens caducados o usados.

    Los tokens de la última hora se conservan aunque estén usados: cuentan para el límite
    de 3 enlaces por hora. Devuelve (sesiones borradas, tokens borrados).
    """
    now = now or utcnow()
    sessions = db.execute(
        delete(AuthSession).where(
            or_(AuthSession.expires_at <= now, AuthSession.last_seen_at <= now - SESSION_IDLE)
        )
    )
    tokens = db.execute(
        delete(AuthToken).where(
            or_(AuthToken.expires_at <= now, AuthToken.used_at.is_not(None)),
            AuthToken.created_at <= now - timedelta(hours=1),
        )
    )
    db.commit()
    return sessions.rowcount, tokens.rowcount
