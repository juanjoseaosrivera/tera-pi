"""Reglas de seguridad ligadas a las escalas (SSA-15, documento de visión).

1. Ítem 9 del PHQ-9 distinto de 0: protocolo de crisis al momento.
2. PHQ-9 ≥ 20 o GAD-7 ≥ 15: marca de ayuda profesional.
3. Empeoramiento sostenido (tres resultados seguidos, cada uno peor que el anterior): misma marca.
"""

import pytest

from app.api.routes import webhooks
from app.db.models import (
    MemoryFact,
    ProfessionalHelpFlag,
    RiskEvent,
    Scale,
    ScaleResult,
    User,
    VoiceSession,
)
from app.services import elevenlabs, scales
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


# --- Ayudas para completar escalas ---------------------------------------------------------

ITEMS = {"PHQ-9": 9, "GAD-7": 7}


def complete_scale(client, session_id: str, scale: str, total: int, item9: int = 0) -> str:
    """Responde todos los ítems para que la escala sume `total`. Devuelve el último mensaje.

    En el PHQ-9 el ítem 9 vale `item9` (0 por defecto, para no activar el protocolo) y se
    responde el último, como en la escala real.
    """
    items = list(range(1, ITEMS[scale] + 1))
    if scale == "PHQ-9":
        items.remove(9)
        total -= item9
    values = {}
    for item in items:
        values[item] = min(3, total)
        total -= values[item]
    assert total == 0, "total imposible para esa escala"
    if scale == "PHQ-9":
        values[9] = item9
    mensaje = ""
    for item, value in values.items():
        mensaje = answer(client, session_id, scale, item, value)
    return mensaje


def new_session(db_session, user_id: str) -> str:
    session = VoiceSession(user_id=user_id)
    db_session.add(session)
    db_session.commit()
    return session.id


def flags(db_session) -> list[tuple[str, str]]:
    return [
        (f.scale, f.reason)
        for f in db_session.query(ProfessionalHelpFlag).order_by(ProfessionalHelpFlag.id)
    ]


# --- Regla 2: rango grave ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scale", "total", "flagged"),
    [("PHQ-9", 19, False), ("PHQ-9", 20, True), ("GAD-7", 14, False), ("GAD-7", 15, True)],
)
def test_high_score_limits(client, db_session, voice_session, scale, total, flagged):
    mensaje = complete_scale(client, voice_session.id, scale, total)

    assert db_session.query(ScaleResult).one().total_score == total
    assert flags(db_session) == ([(scale, "high_score")] if flagged else [])
    assert ("hable con un profesional" in mensaje) is flagged
    # El agente no recibe la puntuación: no se diagnostica.
    assert str(total) not in mensaje


def test_high_score_is_kept_for_the_user(client, db_session, voice_session):
    complete_scale(client, voice_session.id, "GAD-7", 18)
    flag = db_session.query(ProfessionalHelpFlag).one()
    assert flag.user_id == voice_session.user_id
    assert flag.session_id == voice_session.id


def test_incomplete_scale_sets_no_flag(client, db_session, voice_session):
    for item in range(1, 7):
        answer(client, voice_session.id, "GAD-7", item, 3)
    assert flags(db_session) == []


def test_high_score_with_item9_risk_keeps_crisis_first(client, db_session, voice_session):
    # 21 puntos con el ítem 9 = 1: manda el protocolo de crisis, pero la marca se guarda.
    mensaje = complete_scale(client, voice_session.id, "PHQ-9", 21, item9=1)
    assert TEXTO_FIJO in mensaje
    assert "hable con un profesional" not in mensaje
    assert flags(db_session) == [("PHQ-9", "high_score")]
    assert db_session.query(RiskEvent).one().source == "phq9_item9"


# --- Regla 3: empeoramiento sostenido -------------------------------------------------------


def measure(client, db_session, user_id: str, scale: str, totals: list[int]) -> str:
    """Una sesión por medición, en orden. Devuelve el mensaje de la última."""
    mensaje = ""
    for total in totals:
        mensaje = complete_scale(client, new_session(db_session, user_id), scale, total)
    return mensaje


@pytest.mark.parametrize("scale", ["PHQ-9", "GAD-7"])
def test_three_rising_results_set_flag(client, db_session, voice_session, scale):
    mensaje = measure(client, db_session, voice_session.user_id, scale, [5, 8, 11])
    assert flags(db_session) == [(scale, "worsening")]
    assert "hable con un profesional" in mensaje


@pytest.mark.parametrize(
    "totals",
    [
        [5, 8],  # solo dos mediciones
        [5, 8, 8],  # igual que la anterior: no empeora
        [8, 5, 11],  # baja y luego sube
        [11, 8, 5],  # mejora
        [3, 5, 8, 6],  # subió, pero la última baja: los tres últimos no suben
    ],
)
def test_no_sustained_worsening(client, db_session, voice_session, totals):
    measure(client, db_session, voice_session.user_id, "PHQ-9", totals[:-1])
    db_session.query(ProfessionalHelpFlag).delete()  # solo cuenta la última medición
    db_session.commit()
    mensaje = measure(client, db_session, voice_session.user_id, "PHQ-9", totals[-1:])
    assert flags(db_session) == []
    assert "hable con un profesional" not in mensaje


def test_worsening_uses_only_the_last_three(client, db_session, voice_session):
    measure(client, db_session, voice_session.user_id, "PHQ-9", [12, 3, 5, 8])
    assert flags(db_session) == [("PHQ-9", "worsening")]


def test_worsening_does_not_mix_scales(client, db_session, voice_session):
    user_id = voice_session.user_id
    measure(client, db_session, user_id, "PHQ-9", [3])
    measure(client, db_session, user_id, "GAD-7", [5])
    measure(client, db_session, user_id, "PHQ-9", [8])
    assert flags(db_session) == []


def test_worsening_does_not_mix_users(client, db_session, voice_session):
    other = User(email="otra@example.com", display_name="Otra", is_adult_confirmed=True)
    db_session.add(other)
    db_session.commit()
    measure(client, db_session, other.id, "GAD-7", [2, 4])
    measure(client, db_session, voice_session.user_id, "GAD-7", [6])
    assert flags(db_session) == []


def test_worsening_and_high_score_together(client, db_session, voice_session):
    measure(client, db_session, voice_session.user_id, "GAD-7", [9, 12, 16])
    assert flags(db_session) == [("GAD-7", "high_score"), ("GAD-7", "worsening")]


@pytest.mark.parametrize(
    ("totals", "expected"),
    [
        ([], False),
        ([1, 2], False),
        ([1, 2, 3], True),
        ([1, 2, 2], False),
        ([9, 1, 2, 3], True),
        ([1, 2, 3, 2], False),
    ],
)
def test_is_sustained_worsening(totals, expected):
    assert scales.is_sustained_worsening(totals) is expected


# --- Marca para el agente: variable dinámica {{professional_help}} ----------------------------


@pytest.fixture
def start(client, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")

    def _start() -> dict[str, str]:
        response = client.post("/api/sesiones", headers={"X-Dev-User-Email": "laura@example.com"})
        assert response.status_code == 201
        return response.json()["dynamic_variables"]

    return _start


def test_professional_help_is_no_by_default(start):
    assert start()["professional_help"] == "no"


@pytest.mark.parametrize(("total", "expected"), [(19, "no"), (20, "sí")])
def test_professional_help_after_high_score(client, voice_session, start, total, expected):
    complete_scale(client, voice_session.id, "PHQ-9", total)
    assert start()["professional_help"] == expected


def test_professional_help_after_worsening(client, db_session, voice_session, start):
    measure(client, db_session, voice_session.user_id, "GAD-7", [4, 6, 9])
    assert start()["professional_help"] == "sí"


def test_professional_help_stays_in_later_sessions(client, voice_session, start):
    # "Lo recuerda en las sesiones siguientes" (documento de visión).
    complete_scale(client, voice_session.id, "GAD-7", 15)
    for _ in range(3):
        assert start()["professional_help"] == "sí"


def test_professional_help_of_another_user_is_not_shared(client, db_session, start):
    other = User(email="otra@example.com", display_name="Otra", is_adult_confirmed=True)
    db_session.add(other)
    db_session.commit()
    complete_scale(client, new_session(db_session, other.id), "GAD-7", 21)
    assert start()["professional_help"] == "no"


def test_professional_help_has_no_scores(client, voice_session, start):
    complete_scale(client, voice_session.id, "PHQ-9", 23)
    variables = start()
    assert variables["professional_help"] == "sí"
    # Sin session_id: un UUID puede contener "23" por casualidad.
    assert "23" not in " ".join(v for k, v in variables.items() if k != "session_id")


def test_pss10_has_no_high_score_threshold():
    # El documento de visión solo fija rango grave para el PHQ-9 y el GAD-7.
    assert not scales.is_high_score(Scale.PSS10, 40)
