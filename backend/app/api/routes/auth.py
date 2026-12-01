"""Cuentas de usuario (ADR-004): registro, verificación del email, entrar y salir,
restablecer la contraseña y límite de intentos fallidos.

- La contraseña se guarda solo como hash Argon2id en `users.password_hash`; nunca en claro.
- Las respuestas que dirían si un email tiene cuenta (registro, "he olvidado mi contraseña",
  entrar) son iguales exista o no: así no se puede averiguar quién usa Tera-pi.
- Los emails se envían en segundo plano, después de responder: el tiempo de respuesta
  tampoco dice si hay una cuenta.
- La comprobación de `Origin` y JSON (regla 2) está en un middleware para todo `/api/*`
  (app/main.py).
"""

from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, DbSession, SessionCookie
from app.core.config import Settings, get_settings
from app.db.models import AuthTokenKind, Consent, ConsentKind, User, utcnow
from app.services import auth_emails
from app.services.auth_tokens import (
    MAX_TOKENS_PER_HOUR,
    RESET_PASSWORD_TTL,
    SESSION_ABSOLUTE,
    SESSION_COOKIE,
    VERIFY_EMAIL_TTL,
    consume_token,
    create_session,
    delete_all_sessions,
    delete_session,
    invalidate_tokens,
    issue_token,
    peek_token,
    tokens_in_last_hour,
)
from app.services.email import EmailSender, get_email_sender
from app.services.passwords import (
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    validate_new_password,
    verify_dummy,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

Sender = Annotated[EmailSender, Depends(get_email_sender)]

SIGN_UP_MESSAGE = "Revisa tu email para terminar el registro."
VERIFIED_MESSAGE = "Email verificado."
RESEND_MESSAGE = "Si tu email está sin verificar, te hemos enviado un enlace nuevo."
FORGOT_MESSAGE = "Si hay una cuenta con ese email, te hemos enviado un enlace."
RESET_MESSAGE = "Contraseña cambiada. Ya puedes entrar con la nueva."
BAD_LINK = "El enlace no es válido o ha caducado. Pide uno nuevo."
BAD_LOGIN = "Email o contraseña incorrectos"

# ADR-004, regla 9.
MAX_FAILED_LOGINS = 5
LOCK_FIRST = timedelta(minutes=15)
LOCK_MAX = timedelta(hours=1)


class SignUpRequest(BaseModel):
    email: EmailStr = Field(max_length=255)
    nombre: str = Field(min_length=1, max_length=80)
    # Las reglas de longitud se comprueban después de normalizar (NFC). Este tope solo evita
    # cuerpos enormes.
    password: str = Field(max_length=1024)
    mayor_de_edad: Literal[True]
    acepta_terminos: Literal[True]
    acepta_privacidad: Literal[True]
    acepta_datos_salud: Literal[True]


class LoginRequest(BaseModel):
    email: EmailStr = Field(max_length=255)
    password: str = Field(max_length=1024)


class TokenRequest(BaseModel):
    token: str = Field(min_length=1, max_length=128)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr = Field(max_length=255)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=128)
    password: str = Field(max_length=1024)


class MessageResponse(BaseModel):
    detail: str


class MeResponse(BaseModel):
    email: str
    nombre: str
    email_verificado: bool

    @classmethod
    def of(cls, user: User) -> "MeResponse":
        return cls(
            email=user.email,
            nombre=user.display_name,
            email_verificado=user.email_verified_at is not None,
        )


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_ABSOLUTE.total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")


# --- Registro y verificación del email (pasos 1, 3 y 4) -------------------------


@router.post("/registro", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
def sign_up(
    body: SignUpRequest,
    db: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
    background: BackgroundTasks,
    sender: Sender,
) -> MessageResponse:
    email = _normalize_email(body.email)
    display_name = body.nombre.strip()
    if not display_name:
        raise HTTPException(status_code=422, detail="Escribe tu nombre.")

    try:
        password = validate_new_password(body.password, email=email, display_name=display_name)
    except PasswordPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # El hash se calcula también si el email ya existe: así la respuesta tarda lo mismo y su
    # tiempo no dice si hay una cuenta.
    password_hash = hash_password(password)
    existing = db.scalar(select(User).where(User.email == email))
    if existing is not None:
        # Misma respuesta, pero la persona dueña del email recibe un aviso: si se le había
        # olvidado que tenía cuenta, sabe cómo entrar.
        message = auth_emails.account_exists(existing.email, existing.display_name)
        background.add_task(auth_emails.send_quietly, sender, message, existing.id)
        return MessageResponse(detail=SIGN_UP_MESSAGE)

    user = User(
        email=email,
        display_name=display_name,
        is_adult_confirmed=True,
        password_hash=password_hash,
        password_changed_at=utcnow(),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        # Otro registro con el mismo email ha llegado a la vez.
        db.rollback()
        return MessageResponse(detail=SIGN_UP_MESSAGE)

    for kind in (ConsentKind.TERMS, ConsentKind.PRIVACY, ConsentKind.HEALTH_DATA):
        db.add(Consent(user_id=user.id, kind=kind, version=settings.consent_version))
    token = issue_token(db, user, AuthTokenKind.VERIFY_EMAIL, VERIFY_EMAIL_TTL)
    db.commit()
    message = auth_emails.verification(user.email, user.display_name, token)
    background.add_task(auth_emails.send_quietly, sender, message, user.id)
    return MessageResponse(detail=SIGN_UP_MESSAGE)


@router.post("/verificar-email", response_model=MessageResponse)
def verify_email(body: TokenRequest, db: DbSession) -> MessageResponse:
    user = consume_token(db, body.token, AuthTokenKind.VERIFY_EMAIL)
    if user is None:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=BAD_LINK)
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()
    db.commit()
    return MessageResponse(detail=VERIFIED_MESSAGE)


@router.post(
    "/reenviar-verificacion",
    response_model=MessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def resend_verification(
    db: DbSession, user: CurrentUser, background: BackgroundTasks, sender: Sender
) -> MessageResponse:
    """Como mucho 3 enlaces por hora (ADR-004, regla 7). Pasado el límite, no se envía nada."""
    if (
        user.email_verified_at is None
        and tokens_in_last_hour(db, user, AuthTokenKind.VERIFY_EMAIL) < MAX_TOKENS_PER_HOUR
    ):
        token = issue_token(db, user, AuthTokenKind.VERIFY_EMAIL, VERIFY_EMAIL_TTL)
        db.commit()
        message = auth_emails.verification(user.email, user.display_name, token)
        background.add_task(auth_emails.send_quietly, sender, message, user.id)
    return MessageResponse(detail=RESEND_MESSAGE)


# --- Entrar y salir (paso 5) y límite de intentos (paso 7) ----------------------


def _lock_duration(lock_count: int) -> timedelta:
    """15 minutos el primer bloqueo; cada nuevo bloqueo dobla el tiempo, hasta 1 hora."""
    return min(LOCK_FIRST * 2 ** (lock_count - 1), LOCK_MAX)


def _register_failed_login(
    db: DbSession, user: User, background: BackgroundTasks, sender: EmailSender
) -> None:
    """Suma un fallo y, al quinto seguido, bloquea la cuenta (ADR-004, regla 9).

    Los contadores se cambian con UPDATE en la base de datos, no en Python: con 2 workers,
    dos intentos a la vez podrían leer el mismo valor y contar solo uno.
    """
    db.execute(
        update(User)
        .where(User.id == user.id)
        .values(failed_login_count=User.failed_login_count + 1)
    )
    # Solo la petición que hace este UPDATE bloquea la cuenta y envía el aviso.
    locked = db.execute(
        update(User)
        .where(User.id == user.id, User.failed_login_count >= MAX_FAILED_LOGINS)
        .values(failed_login_count=0, lock_count=User.lock_count + 1)
    )
    db.commit()
    if locked.rowcount != 1:
        return
    db.refresh(user)
    wait = _lock_duration(user.lock_count)
    user.locked_until = utcnow() + wait
    db.commit()
    message = auth_emails.account_locked(user.email, user.display_name, wait)
    background.add_task(auth_emails.send_quietly, sender, message, user.id)


@router.post("/login", response_model=MeResponse)
def login(
    body: LoginRequest,
    response: Response,
    db: DbSession,
    background: BackgroundTasks,
    sender: Sender,
    session_token: SessionCookie = None,
):
    # Las respuestas de error se devuelven (no se lanzan) para que se envíe el aviso de
    # bloqueo: FastAPI no ejecuta las tareas en segundo plano si se lanza una excepción.
    rejected = JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": BAD_LOGIN})

    user = db.scalar(select(User).where(User.email == _normalize_email(body.email)))
    if user is None or user.password_hash is None:
        # Mismo tiempo de respuesta que con una cuenta real.
        verify_dummy(body.password)
        return rejected

    correct = verify_password(user.password_hash, body.password)
    if user.locked_until is not None and user.locked_until > utcnow():
        # Durante un bloqueo los intentos no cuentan, ni siquiera el correcto.
        return rejected
    if not correct:
        _register_failed_login(db, user, background, sender)
        return rejected

    user.failed_login_count = 0
    user.lock_count = 0
    user.locked_until = None
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
    if session_token:
        # La sesión anterior de este navegador deja de valer: siempre un token nuevo.
        delete_session(db, session_token)
    token = create_session(db, user)
    db.commit()
    _set_session_cookie(response, token)
    return MeResponse.of(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(response: Response, db: DbSession, session_token: SessionCookie = None) -> None:
    if session_token:
        delete_session(db, session_token)
        db.commit()
    _clear_session_cookie(response)


@router.get("/me", response_model=MeResponse)
def me(user: CurrentUser) -> MeResponse:
    return MeResponse.of(user)


# --- Restablecer la contraseña (paso 6) ------------------------------------------


@router.post(
    "/olvide-contrasena", response_model=MessageResponse, status_code=status.HTTP_202_ACCEPTED
)
def forgot_password(
    body: ForgotPasswordRequest, db: DbSession, background: BackgroundTasks, sender: Sender
) -> MessageResponse:
    """Siempre la misma respuesta (ADR-004, regla 8). Como mucho 3 enlaces por hora."""
    user = db.scalar(select(User).where(User.email == _normalize_email(body.email)))
    if (
        user is not None
        and tokens_in_last_hour(db, user, AuthTokenKind.RESET_PASSWORD) < MAX_TOKENS_PER_HOUR
    ):
        token = issue_token(db, user, AuthTokenKind.RESET_PASSWORD, RESET_PASSWORD_TTL)
        db.commit()
        message = auth_emails.password_reset(user.email, user.display_name, token)
        background.add_task(auth_emails.send_quietly, sender, message, user.id)
    return MessageResponse(detail=FORGOT_MESSAGE)


@router.post("/restablecer-contrasena", response_model=MessageResponse)
def reset_password(
    body: ResetPasswordRequest,
    response: Response,
    db: DbSession,
    background: BackgroundTasks,
    sender: Sender,
) -> MessageResponse:
    user = peek_token(db, body.token, AuthTokenKind.RESET_PASSWORD)
    if user is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=BAD_LINK)
    try:
        password = validate_new_password(
            body.password, email=user.email, display_name=user.display_name
        )
    except PasswordPolicyError as exc:
        # El enlace sigue valiendo: puede probar otra contraseña.
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if consume_token(db, body.token, AuthTokenKind.RESET_PASSWORD) is None:
        # Otra petición lo ha usado a la vez.
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=BAD_LINK)

    now = utcnow()
    user.password_hash = hash_password(password)
    user.password_changed_at = now
    # Ha demostrado que recibe los emails de esa dirección (regla 7).
    if user.email_verified_at is None:
        user.email_verified_at = now
    # Un restablecimiento desbloquea la cuenta (regla 9).
    user.failed_login_count = 0
    user.lock_count = 0
    user.locked_until = None
    invalidate_tokens(db, user, AuthTokenKind.RESET_PASSWORD)
    delete_all_sessions(db, user)
    db.commit()
    # Este navegador tampoco conserva una sesión: se entra con la contraseña nueva.
    _clear_session_cookie(response)
    message = auth_emails.password_changed(user.email, user.display_name)
    background.add_task(auth_emails.send_quietly, sender, message, user.id)
    return MessageResponse(detail=RESET_MESSAGE)
