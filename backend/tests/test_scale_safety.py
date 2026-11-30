"""Reglas de seguridad ligadas a las escalas (SSA-15, documento de visión).

1. Ítem 9 del PHQ-9 distinto de 0: protocolo de crisis al momento.
2. PHQ-9 ≥ 20 o GAD-7 ≥ 15: marca de ayuda profesional.
3. Empeoramiento sostenido (tres resultados seguidos, cada uno peor que el anterior): misma marca.
"""

import pytest

from app.api.routes import webhooks
from app.db.models import MemoryFact, RiskEvent
from app.services.crisis_gate import TEXTO_FIJO
from tests.conftest import TOOL_HEADERS
from tests.test_api import _risk_payload, post_webhook


def answer(client, session_id: str, scale: str, item: int, value: int):
    body = {"session_id": session_id, "escala": scale, "item": item, "valor": value}
    response = client.post("/tools/registrar-respuesta-escala", json=body, headers=TOOL_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["mensaje"]


# --- Regla 1: ítem 9 del PHQ-9 -------------------------------------------------------------


def test_phq9_item9_zero_is_not_risk(client, db_session, voice_session):
    mensaje = answer(client, voice_session.id, "PHQ-9", 9, 0)

    db_session.refresh(voice_session)
    assert voice_session.risk_flag is False
    assert db_session.query(RiskEvent).count() == 0
    assert "protocolo de crisis" not in mensaje


@pytest.mark.parametrize("value", [1, 2, 3])
def test_phq9_item9_not_zero_starts_crisis_protocol(client, db_session, voice_session, value):
    mensaje = answer(client, voice_session.id, "PHQ-9", 9, value)

    db_session.refresh(voice_session)
    assert voice_session.risk_flag is True
    event = db_session.query(RiskEvent).one()
    assert event.source == "phq9_item9"
    assert event.session_id == voice_session.id
    # El agente recibe la orden y el texto fijo de docs/protocolo-crisis.md, palabra por palabra.
    assert "activa el protocolo de crisis ahora" in mensaje
    assert TEXTO_FIJO in mensaje


def test_phq9_item9_risk_in_the_middle_of_the_scale(client, db_session, voice_session):
    # El orden de las preguntas no importa: el riesgo se detecta en cuanto llega el ítem 9.
    for item in range(1, 5):
        answer(client, voice_session.id, "PHQ-9", item, 1)
    mensaje = answer(client, voice_session.id, "PHQ-9", 9, 1)
    assert TEXTO_FIJO in mensaje
    assert db_session.query(RiskEvent).one().source == "phq9_item9"


def test_phq9_item9_risk_keeps_no_memory(client, db_session, voice_session):
    # SSA-49: una sesión con riesgo por el PHQ-9 no deja recuerdos ni el resumen del LLM.
    answer(client, voice_session.id, "PHQ-9", 9, 2)
    post_webhook(client, _risk_payload(voice_session.id, riesgo_detectado=False))

    db_session.refresh(voice_session)
    assert db_session.query(MemoryFact).count() == 0
    assert voice_session.summary == webhooks.RISK_SESSION_SUMMARY
