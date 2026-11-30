"""Registro de usuarios (ADR-004).

La contraseña se guarda solo como hash Argon2id en `users.password_hash`; nunca en claro.

La respuesta del registro es siempre la misma, exista o no ya una cuenta con ese email: así
no se puede averiguar quién usa Tera-pi (como en las reglas 8 y 9 de ADR-004).
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbSession
from app.core.config import Settings, get_settings
from app.core.security import require_trusted_origin_json
from app.db.models import Consent, ConsentKind, User, utcnow
from app.services.passwords import PasswordPolicyError, hash_password, validate_new_password

router = APIRouter(
    prefix="/api/auth",
    tags=["auth"],
    dependencies=[Depends(require_trusted_origin_json)],
)

SIGN_UP_MESSAGE = "Revisa tu email para terminar el registro."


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


class MessageResponse(BaseModel):
    detail: str


@router.post("/registro", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
def sign_up(
    body: SignUpRequest,
    db: DbSession,
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    email = body.email.strip().lower()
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
    if db.scalar(select(User.id).where(User.email == email)) is not None:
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
    db.commit()
    return MessageResponse(detail=SIGN_UP_MESSAGE)
