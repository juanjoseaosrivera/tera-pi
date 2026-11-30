"""Server tools: endpoints que el agente de ElevenLabs llama durante la conversación.

Cada herramienta se configura en el agente con:
- método POST y la URL https://api.tera-pi.pygmalion.cloud/tools/<nombre>;
- la cabecera X-Tool-Secret con el secreto compartido (guardado como secreto en ElevenLabs);
- el parámetro session_id como variable dinámica {{session_id}}.

Las respuestas son mensajes cortos en español: el LLM del agente los lee para seguir.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbSession, load_session
from app.core.security import require_tool_secret
from app.db.models import (
    Guideline,
    GuidelineStatus,
    RiskEvent,
    RiskSource,
    Scale,
    ScaleResponse,
    ScaleResult,
)
from app.services import professional_help, scales
from app.services.crisis_gate import TEXTO_FIJO
from app.services.memory import is_duplicate_fact

router = APIRouter(
    prefix="/tools", tags=["server tools"], dependencies=[Depends(require_tool_secret)]
)


class ToolResult(BaseModel):
    ok: bool = True
    mensaje: str


class MoodIn(BaseModel):
    session_id: str
    momento: Literal["inicio", "final"]
    valor: Annotated[int, Field(ge=1, le=10)]


@router.post("/registrar-animo", response_model=ToolResult)
def register_mood(body: MoodIn, db: DbSession) -> ToolResult:
    session = load_session(db, body.session_id)
    if body.momento == "inicio":
        session.mood_start = body.valor
    else:
        session.mood_end = body.valor
    db.commit()
    return ToolResult(mensaje=f"Ánimo de {body.momento} registrado: {body.valor}.")


class GuidelineIn(BaseModel):
    session_id: str
    texto: Annotated[str, Field(min_length=3, max_length=500)]


@router.post("/guardar-pauta", response_model=ToolResult)
def save_guideline(body: GuidelineIn, db: DbSession) -> ToolResult:
    session = load_session(db, body.session_id)
    text = body.texto.strip()

    # Si ya hay una pauta pendiente que dice lo mismo, no se duplica. El texto está cifrado,
    # así que se compara en Python (como los recuerdos), no en SQL.
    pending = db.scalars(
        select(Guideline.text).where(
            Guideline.user_id == session.user_id, Guideline.status == GuidelineStatus.PENDING
        )
    ).all()
    if is_duplicate_fact(text, list(pending)):
        return ToolResult(
            mensaje="Esa pauta ya estaba pendiente: no hace falta guardarla otra vez."
        )

    db.add(Guideline(user_id=session.user_id, session_id=session.id, text=text))
    db.commit()
    return ToolResult(mensaje="Pauta guardada.")


class GuidelineReviewIn(BaseModel):
    session_id: str
    pauta_id: int
    estado: Literal["done", "partial", "dropped"]


@router.post("/revisar-pauta", response_model=ToolResult)
def review_guideline(body: GuidelineReviewIn, db: DbSession) -> ToolResult:
    """Marca cómo le fue a la persona con una pauta de una sesión anterior.

    `pauta_id` es el número que el agente ve entre corchetes en {{pautas_pendientes}}.
    Solo se aceptan pautas del mismo usuario que la sesión (ADR-002, regla 4): el id de una
    pauta es un entero fácil de adivinar, a diferencia del UUID de la sesión.
    """
    session = load_session(db, body.session_id)
    guideline = db.get(Guideline, body.pauta_id)
    if guideline is None or guideline.user_id != session.user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pauta no encontrada")
    if guideline.session_id == session.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Esa pauta se acaba de acordar: se revisa en la próxima sesión",
        )
    guideline.status = GuidelineStatus(body.estado)
    guideline.reviewed_in_session_id = session.id
    db.commit()
    return ToolResult(mensaje="Revisión de la pauta guardada.")


class RiskIn(BaseModel):
    session_id: str
    motivo: Annotated[str, Field(max_length=1000)] = ""


@router.post("/registrar-riesgo", response_model=ToolResult)
def register_risk(body: RiskIn, db: DbSession) -> ToolResult:
    session = load_session(db, body.session_id)
    session.risk_flag = True
    db.add(
        RiskEvent(
            user_id=session.user_id,
            session_id=session.id,
            source=RiskSource.TOOL,
            reason=body.motivo or None,
        )
    )
    db.commit()
    # TODO: enviar una alerta (correo o Telegram) al responsable del proyecto.
    return ToolResult(
        mensaje=(
            "Riesgo registrado. Protocolo de crisis: deja la sesión y di ahora el texto fijo "
            "del protocolo, completo (024 y 112), y pregunta si está a salvo. No cuelgues."
        )
    )


# Respuesta cuando el ítem 9 del PHQ-9 no es 0 (docs/protocolo-crisis.md, "Qué hace el
# agente", paso 1: después de esta herramienta, el agente llama a registrar-riesgo).
PHQ9_RISK_MESSAGE = (
    "Respuesta registrada. ATENCIÓN: indica riesgo. Interrumpe el cuestionario y activa el "
    "protocolo de crisis ahora: llama a registrar-riesgo y di el texto fijo del protocolo, "
    f"palabra por palabra: «{TEXTO_FIJO}» No vuelvas al cuestionario y no cuelgues."
)

# Respuesta cuando una escala completa activa la marca de ayuda profesional (SSA-15).
PROFESSIONAL_HELP_MESSAGE = (
    "Al terminar el cuestionario, recomienda a la persona con claridad que hable con un "
    "profesional. No le digas la puntuación ni hables de diagnóstico."
)


class ScaleAnswerIn(BaseModel):
    session_id: str
    escala: Scale
    item: int
    valor: int


@router.post("/registrar-respuesta-escala", response_model=ToolResult)
def register_scale_answer(body: ScaleAnswerIn, db: DbSession) -> ToolResult:
    session = load_session(db, body.session_id)
    try:
        scales.validate_answer(body.escala, body.item, body.valor)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    db.add(
        ScaleResponse(
            user_id=session.user_id,
            session_id=session.id,
            scale=body.escala,
            item_number=body.item,
            value=body.valor,
        )
    )
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Ese ítem ya estaba respondido"
        ) from exc

    risk = scales.is_risk_answer(body.escala, body.item, body.valor)
    if risk:
        session.risk_flag = True
        db.add(
            RiskEvent(
                user_id=session.user_id,
                session_id=session.id,
                source=RiskSource.PHQ9_ITEM9,
                reason=f"PHQ-9 ítem 9 = {body.valor}",
            )
        )

    rows = db.execute(
        select(ScaleResponse.item_number, ScaleResponse.value).where(
            ScaleResponse.session_id == session.id, ScaleResponse.scale == body.escala
        )
    )
    answers = {item: value for item, value in rows}
    total = scales.total_score(body.escala, answers)
    help_reasons = []
    if total is not None:
        db.add(
            ScaleResult(
                user_id=session.user_id,
                session_id=session.id,
                scale=body.escala,
                total_score=total,
            )
        )
        help_reasons = professional_help.evaluate_result(db, session, body.escala, total)
    db.commit()

    if risk:
        # SSA-15: el texto fijo va en la respuesta, palabra por palabra, para que el agente no
        # lo improvise. El motivo no se devuelve: el riesgo no entra en la memoria (SSA-49).
        return ToolResult(mensaje=PHQ9_RISK_MESSAGE)
    if help_reasons:
        # La marca queda para las próximas sesiones ({{professional_help}}); hoy se dice ya.
        return ToolResult(
            mensaje=f"Respuesta registrada. {body.escala} completado. {PROFESSIONAL_HELP_MESSAGE}"
        )
    if total is not None:
        return ToolResult(mensaje=f"Respuesta registrada. {body.escala} completado.")
    return ToolResult(mensaje="Respuesta registrada.")
