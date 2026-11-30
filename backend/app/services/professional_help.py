"""Marca de "ayuda profesional" (SSA-15, reglas de seguridad del documento de visión).

Cuando una escala queda completa, se comprueba:
- rango grave: PHQ-9 ≥ 20 o GAD-7 ≥ 15;
- empeoramiento sostenido: los tres últimos resultados de la misma escala suben cada vez.

Si se cumple alguna, se guarda una fila en professional_help_flags. Al empezar cada sesión,
la variable dinámica {{professional_help}} le dice al agente que recomiende con claridad
acudir a un profesional. Se decide aquí, en código, no a criterio del LLM.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    ProfessionalHelpFlag,
    ProfessionalHelpReason,
    Scale,
    ScaleResult,
    VoiceSession,
)
from app.services import scales


def evaluate_result(
    db: Session, session: VoiceSession, scale: Scale, total: int
) -> list[ProfessionalHelpReason]:
    """Guarda la marca si el resultado recién guardado (ya en `db`) cumple alguna regla."""
    reasons = []
    if scales.is_high_score(scale, total):
        reasons.append(ProfessionalHelpReason.HIGH_SCORE)

    db.flush()  # el resultado recién añadido tiene que entrar en la consulta
    latest = db.scalars(
        select(ScaleResult.total_score)
        .where(ScaleResult.user_id == session.user_id, ScaleResult.scale == scale)
        # Con la misma fecha (dos escalas en un segundo), manda el orden de inserción.
        .order_by(ScaleResult.completed_at.desc(), ScaleResult.id.desc())
        .limit(scales.WORSENING_RESULTS)
    ).all()
    if scales.is_sustained_worsening(list(reversed(latest))):
        reasons.append(ProfessionalHelpReason.WORSENING)

    for reason in reasons:
        db.add(
            ProfessionalHelpFlag(
                user_id=session.user_id, session_id=session.id, scale=scale, reason=reason
            )
        )
    return reasons


def has_flag(db: Session, user_id: str) -> bool:
    return (
        db.scalar(
            select(ProfessionalHelpFlag.id).where(ProfessionalHelpFlag.user_id == user_id).limit(1)
        )
        is not None
    )
