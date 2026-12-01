import json
import time
from datetime import timedelta

import pytest
from pydantic import SecretStr, ValidationError

from app.api.routes import webhooks
from app.core.config import Settings, get_settings
from app.db.models import (
    Guideline,
    MemoryFact,
    RiskEvent,
    Scale,
    ScaleResult,
    SessionStatus,
    User,
    VoiceSession,
    utcnow,
)
from app.services import elevenlabs
from tests.conftest import FRONTEND_HEADERS, TOOL_HEADERS
from tests.test_core import sign


def post_session(client, headers):
    """POST /api/sesiones como lo hace el navegador: con Origin y cuerpo JSON (ADR-004)."""
    return client.post("/api/sesiones", json={}, headers={**FRONTEND_HEADERS, **headers})


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/health/db").json() == {"status": "ok"}


# --- Inicio de sesión ---------------------------------------------------------


def test_start_session_returns_signed_url_and_memory(client, db_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    response = post_session(client, {"X-Dev-User-Email": "Laura@Example.com"})

    assert response.status_code == 201
    body = response.json()
    assert body["signed_url"] == "wss://example/signed"
    variables = body["dynamic_variables"]
    assert variables["session_id"] == body["session_id"]
    assert variables["nombre"] == "Laura"
    assert variables["es_primera_sesion"] == "sí"
    assert db_session.get(VoiceSession, body["session_id"]) is not None


def test_start_session_includes_previous_memory(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.COMPLETED
    voice_session.summary = "Habló del estrés en el trabajo."
    voice_session.mood_start, voice_session.mood_end = 3, 6
    db_session.add(
        Guideline(user_id=voice_session.user_id, session_id=voice_session.id, text="Caminar")
    )
    db_session.add(MemoryFact(user_id=voice_session.user_id, fact="Trabaja de noche"))
    db_session.commit()

    variables = post_session(client, {"X-Dev-User-Email": "laura@example.com"}).json()[
        "dynamic_variables"
    ]

    assert variables["es_primera_sesion"] == "no"
    assert "estrés en el trabajo" in variables["resumen_previo"]
    guideline_id = db_session.query(Guideline).one().id
    assert f"[{guideline_id}] Caminar" in variables["pautas_pendientes"]
    assert "Trabaja de noche" in variables["cosas_a_recordar"]
    assert "3→6" in variables["tendencia_animo"]


def test_start_session_requires_user(client):
    assert client.post("/api/sesiones", json={}, headers=FRONTEND_HEADERS).status_code == 401


def test_start_session_lists_due_scales(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    headers = {"X-Dev-User-Email": "laura@example.com"}

    first = post_session(client, headers).json()["dynamic_variables"]
    assert first["escalas_pendientes"] == "PHQ-9, GAD-7"

    # PHQ-9 hecho hace 3 días: no toca. GAD-7 hecho hace 20 días: toca otra vez.
    now = utcnow()
    for scale, days_ago in ((Scale.PHQ9, 3), (Scale.GAD7, 20)):
        db_session.add(
            ScaleResult(
                user_id=voice_session.user_id,
                session_id=voice_session.id,
                scale=scale,
                total_score=5,
                completed_at=now - timedelta(days=days_ago),
            )
        )
    db_session.commit()

    later = post_session(client, headers).json()["dynamic_variables"]
    assert later["escalas_pendientes"] == "GAD-7"


def test_dev_auth_allowlist(client, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    settings = get_settings()
    monkeypatch.setattr(settings, "dev_auth_allowed_emails", "juanjo@example.com")

    intruso = post_session(client, {"X-Dev-User-Email": "otro@example.com"})
    assert intruso.status_code == 403
    permitido = post_session(client, {"X-Dev-User-Email": "Juanjo@Example.com"})
    assert permitido.status_code == 201


def test_dev_auth_token(client, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    settings = get_settings()
    monkeypatch.setattr(settings, "dev_auth_token", SecretStr("t" * 40))
    email = {"X-Dev-User-Email": "laura@example.com"}

    assert post_session(client, email).status_code == 401
    bad = {**email, "X-Dev-Token": "x" * 40}
    assert post_session(client, bad).status_code == 401
    good = {**email, "X-Dev-Token": "t" * 40}
    assert post_session(client, good).status_code == 201

    # Vacío (como en el .env local de ejemplo) = sin token.
    monkeypatch.setattr(settings, "dev_auth_token", SecretStr(""))
    assert post_session(client, email).status_code == 201


def test_production_requires_dev_auth_allowlist_and_token(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("EMAIL_BACKEND", "scaleway")
    monkeypatch.setenv("SCALEWAY_SECRET_KEY", "scw-secret")
    monkeypatch.setenv("SCALEWAY_PROJECT_ID", "project-id")
    monkeypatch.setenv("FRONTEND_BASE_URL", "https://tera-pi.pygmalion.cloud")
    monkeypatch.setenv("ALLOW_DEV_AUTH", "true")
    monkeypatch.setenv("DEV_AUTH_ALLOWED_EMAILS", "")
    monkeypatch.setenv("DEV_AUTH_TOKEN", "t" * 40)
    with pytest.raises(ValidationError, match="DEV_AUTH_ALLOWED_EMAILS"):
        Settings(_env_file=None)

    monkeypatch.setenv("DEV_AUTH_ALLOWED_EMAILS", "juanjo@example.com")
    monkeypatch.setenv("DEV_AUTH_TOKEN", "corto")
    with pytest.raises(ValidationError, match="DEV_AUTH_TOKEN"):
        Settings(_env_file=None)

    monkeypatch.setenv("DEV_AUTH_TOKEN", "t" * 40)
    assert Settings(_env_file=None).dev_auth_allowed_email_set == {"juanjo@example.com"}


# --- Server tools -------------------------------------------------------------


def test_tools_reject_missing_secret(client, voice_session):
    body = {"session_id": voice_session.id, "momento": "inicio", "valor": 4}
    assert client.post("/tools/registrar-animo", json=body).status_code == 401
    bad = {"X-Tool-Secret": "incorrecto"}
    assert client.post("/tools/registrar-animo", json=body, headers=bad).status_code == 401


def test_register_mood(client, db_session, voice_session):
    body = {"session_id": voice_session.id, "momento": "inicio", "valor": 4}
    response = client.post("/tools/registrar-animo", json=body, headers=TOOL_HEADERS)
    assert response.status_code == 200
    db_session.refresh(voice_session)
    assert voice_session.mood_start == 4


def test_register_mood_validates_range(client, voice_session):
    body = {"session_id": voice_session.id, "momento": "final", "valor": 11}
    assert client.post("/tools/registrar-animo", json=body, headers=TOOL_HEADERS).status_code == 422


def test_unknown_session(client):
    body = {"session_id": "no-existe", "texto": "Caminar"}
    assert client.post("/tools/guardar-pauta", json=body, headers=TOOL_HEADERS).status_code == 404


def test_save_guideline(client, db_session, voice_session):
    body = {"session_id": voice_session.id, "texto": "Escribir tres cosas buenas"}
    assert client.post("/tools/guardar-pauta", json=body, headers=TOOL_HEADERS).status_code == 200
    assert db_session.query(Guideline).one().text == "Escribir tres cosas buenas"


def _previous_guideline(db_session, voice_session, text="Caminar"):
    """Pauta de una sesión anterior del mismo usuario que `voice_session`."""
    previous = VoiceSession(user_id=voice_session.user_id, status=SessionStatus.COMPLETED)
    db_session.add(previous)
    db_session.flush()
    guideline = Guideline(user_id=voice_session.user_id, session_id=previous.id, text=text)
    db_session.add(guideline)
    db_session.commit()
    return guideline


@pytest.mark.parametrize("estado", ["done", "partial", "dropped"])
def test_review_guideline(client, db_session, voice_session, estado):
    guideline = _previous_guideline(db_session, voice_session)
    response = client.post(
        "/tools/revisar-pauta",
        json={"session_id": voice_session.id, "pauta_id": guideline.id, "estado": estado},
        headers=TOOL_HEADERS,
    )
    assert response.status_code == 200
    db_session.refresh(guideline)
    assert guideline.status == estado
    assert guideline.reviewed_in_session_id == voice_session.id


def test_reviewed_guideline_is_no_longer_pending(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    done = _previous_guideline(db_session, voice_session, "Caminar")
    _previous_guideline(db_session, voice_session, "Leer")
    client.post(
        "/tools/revisar-pauta",
        json={"session_id": voice_session.id, "pauta_id": done.id, "estado": "done"},
        headers=TOOL_HEADERS,
    )
    variables = post_session(client, {"X-Dev-User-Email": "laura@example.com"}).json()[
        "dynamic_variables"
    ]
    assert "Caminar" not in variables["pautas_pendientes"]
    assert "Leer" in variables["pautas_pendientes"]


def test_review_guideline_of_another_user_is_rejected(client, db_session, voice_session):
    other = User(email="otro@example.com", display_name="Otro", is_adult_confirmed=True)
    db_session.add(other)
    db_session.flush()
    other_session = VoiceSession(user_id=other.id)
    db_session.add(other_session)
    db_session.flush()
    foreign = Guideline(user_id=other.id, session_id=other_session.id, text="Ajena")
    db_session.add(foreign)
    db_session.commit()

    response = client.post(
        "/tools/revisar-pauta",
        json={"session_id": voice_session.id, "pauta_id": foreign.id, "estado": "done"},
        headers=TOOL_HEADERS,
    )
    assert response.status_code == 404
    db_session.refresh(foreign)
    assert foreign.status == "pending"


def test_review_guideline_from_same_session_is_rejected(client, db_session, voice_session):
    fresh = Guideline(user_id=voice_session.user_id, session_id=voice_session.id, text="Nueva")
    db_session.add(fresh)
    db_session.commit()
    response = client.post(
        "/tools/revisar-pauta",
        json={"session_id": voice_session.id, "pauta_id": fresh.id, "estado": "done"},
        headers=TOOL_HEADERS,
    )
    assert response.status_code == 409


def test_review_guideline_validates_estado(client, db_session, voice_session):
    guideline = _previous_guideline(db_session, voice_session)
    response = client.post(
        "/tools/revisar-pauta",
        json={"session_id": voice_session.id, "pauta_id": guideline.id, "estado": "hecha"},
        headers=TOOL_HEADERS,
    )
    assert response.status_code == 422


def test_register_risk(client, db_session, voice_session):
    body = {"session_id": voice_session.id, "motivo": "Expresa desesperanza"}
    response = client.post("/tools/registrar-riesgo", json=body, headers=TOOL_HEADERS)
    assert "024" in response.json()["mensaje"]
    db_session.refresh(voice_session)
    assert voice_session.risk_flag
    assert db_session.query(RiskEvent).one().source == "tool"


def test_phq9_item9_triggers_risk(client, db_session, voice_session):
    body = {"session_id": voice_session.id, "escala": "PHQ-9", "item": 9, "valor": 1}
    response = client.post("/tools/registrar-respuesta-escala", json=body, headers=TOOL_HEADERS)
    assert "protocolo de crisis" in response.json()["mensaje"]
    assert db_session.query(RiskEvent).one().source == "phq9_item9"


def test_completed_scale_stores_total(client, db_session, voice_session):
    for item in range(1, 8):
        body = {"session_id": voice_session.id, "escala": "GAD-7", "item": item, "valor": 2}
        response = client.post("/tools/registrar-respuesta-escala", json=body, headers=TOOL_HEADERS)
        assert response.status_code == 200
    assert "completado" in response.json()["mensaje"]
    assert db_session.query(ScaleResult).one().total_score == 14


def test_duplicate_scale_item(client, voice_session):
    body = {"session_id": voice_session.id, "escala": "GAD-7", "item": 1, "valor": 2}
    client.post("/tools/registrar-respuesta-escala", json=body, headers=TOOL_HEADERS)
    second = client.post("/tools/registrar-respuesta-escala", json=body, headers=TOOL_HEADERS)
    assert second.status_code == 409


# --- Webhook post-llamada -----------------------------------------------------


def webhook_payload(session_id: str) -> bytes:
    def collected(key, value):
        return {"data_collection_id": key, "value": value, "rationale": "..."}

    return json.dumps(
        {
            "type": "post_call_transcription",
            "event_timestamp": int(time.time()),
            "data": {
                "agent_id": "agent_test",
                "conversation_id": "conv_123",
                "transcript": [{"role": "user", "message": "Esto no se debe guardar"}],
                "analysis": {
                    "transcript_summary": "Habló del trabajo y le ayudó la respiración.",
                    "data_collection_results": {
                        "animo_inicial": collected("animo_inicial", 5),
                        "animo_final": collected("animo_final", 7),
                        # Ya no se usa, pero un agente con la configuración antigua aún lo envía.
                        "pautas_acordadas": collected("pautas_acordadas", "- Caminar\n- Leer"),
                        "cosas_a_recordar": collected("cosas_a_recordar", "Tiene un perro"),
                        "riesgo_detectado": collected("riesgo_detectado", False),
                    },
                },
                "conversation_initiation_client_data": {
                    "dynamic_variables": {"session_id": session_id}
                },
            },
        }
    ).encode()


def post_webhook(client, body: bytes, signature: str | None = None):
    headers = {"Content-Type": "application/json"}
    headers["ElevenLabs-Signature"] = signature or sign(body, int(time.time()))
    return client.post("/webhooks/elevenlabs", content=body, headers=headers)


def test_webhook_rejects_bad_signature(client, voice_session):
    body = webhook_payload(voice_session.id)
    assert post_webhook(client, body, signature="t=1,v0=abc").status_code == 401


def test_webhook_processes_session(client, db_session, voice_session):
    response = post_webhook(client, webhook_payload(voice_session.id))
    assert response.json() == {"status": "processed"}

    db_session.refresh(voice_session)
    assert voice_session.status == SessionStatus.COMPLETED
    assert voice_session.elevenlabs_conversation_id == "conv_123"
    assert (voice_session.mood_start, voice_session.mood_end) == (5, 7)
    assert voice_session.summary.startswith("Habló del trabajo")
    # Las pautas solo se crean con guardar-pauta: el análisis no las inventa.
    assert db_session.query(Guideline).count() == 0
    assert db_session.query(MemoryFact).one().fact == "Tiene un perro"
    assert db_session.query(RiskEvent).count() == 0


def test_webhook_is_idempotent(client, db_session, voice_session):
    body = webhook_payload(voice_session.id)
    post_webhook(client, body)
    assert post_webhook(client, body).json() == {"status": "duplicate"}
    assert db_session.query(MemoryFact).count() == 1


def test_webhook_ignores_other_events(client):
    body = json.dumps({"type": "post_call_audio", "data": {"conversation_id": "c"}}).encode()
    assert post_webhook(client, body).json() == {"status": "ignored"}


def test_webhook_skips_known_memory_facts(client, db_session, voice_session):
    # El análisis repite, con otras palabras, algo que ya sabíamos, y añade un dato nuevo.
    db_session.add(
        MemoryFact(user_id=voice_session.user_id, fact="Le cansa estar mucho tiempo en casa.")
    )
    db_session.commit()
    payload = json.loads(webhook_payload(voice_session.id))
    payload["data"]["analysis"]["data_collection_results"]["cosas_a_recordar"]["value"] = (
        "Se cansa de estar mucho tiempo en casa.\nTiene un perro.\nTiene un perro"
    )
    post_webhook(client, json.dumps(payload).encode())

    facts = sorted(f.fact for f in db_session.query(MemoryFact).all())
    assert facts == ["Le cansa estar mucho tiempo en casa.", "Tiene un perro."]


# --- Nombre en el login de prueba ---------------------------------------------


def test_dev_auth_display_name(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    headers = {"X-Dev-User-Email": "laura@example.com"}
    assert post_session(client, headers).json()["dynamic_variables"]["nombre"] == "Laura"

    monkeypatch.setattr(get_settings(), "dev_auth_display_name", "Laurita")
    variables = post_session(client, headers).json()["dynamic_variables"]
    assert variables["nombre"] == "Laurita"


def test_webhook_marks_session_abandoned_before_check_in(client, db_session, voice_session):
    # Se colgó tras el saludo: ni ánimo ni pautas. No debe usarse como memoria...
    payload = json.loads(webhook_payload(voice_session.id))
    payload["data"]["analysis"]["data_collection_results"]["animo_inicial"]["value"] = None
    payload["data"]["analysis"]["data_collection_results"]["animo_final"]["value"] = None
    payload["data"]["analysis"]["data_collection_results"]["riesgo_detectado"]["value"] = True
    post_webhook(client, json.dumps(payload).encode())

    db_session.refresh(voice_session)
    assert voice_session.status == SessionStatus.ABANDONED
    assert voice_session.summary is None
    assert db_session.query(MemoryFact).count() == 0
    # ...pero el riesgo se registra siempre.
    assert voice_session.risk_flag is True
    assert db_session.query(RiskEvent).count() == 1


def test_abandoned_session_is_not_previous_memory(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.ABANDONED
    voice_session.summary = "El agente saludó al usuario."
    db_session.commit()

    variables = post_session(client, {"X-Dev-User-Email": "laura@example.com"}).json()[
        "dynamic_variables"
    ]
    assert variables["es_primera_sesion"] == "sí"
    assert "saludó" not in variables["resumen_previo"]


def test_webhook_mood_from_tool_has_priority(client, db_session, voice_session):
    # La herramienta guardó 3 y 6; el análisis dice 5 y 7. Mandan las herramientas.
    voice_session.mood_start, voice_session.mood_end = 3, 6
    db_session.commit()
    post_webhook(client, webhook_payload(voice_session.id))
    db_session.refresh(voice_session)
    assert (voice_session.mood_start, voice_session.mood_end) == (3, 6)


@pytest.mark.parametrize("value", [0, 11, "nueve", True])
def test_webhook_ignores_invalid_mood(client, db_session, voice_session, value):
    payload = json.loads(webhook_payload(voice_session.id))
    payload["data"]["analysis"]["data_collection_results"]["animo_inicial"]["value"] = value
    post_webhook(client, json.dumps(payload).encode())
    db_session.refresh(voice_session)
    assert voice_session.mood_start is None


def test_save_guideline_skips_pending_duplicate(client, db_session, voice_session):
    body = {"session_id": voice_session.id, "texto": "Ir al gimnasio tres días por semana"}
    client.post("/tools/guardar-pauta", json=body, headers=TOOL_HEADERS)
    again = {**body, "texto": "ir al gimnasio tres dias por semana."}
    response = client.post("/tools/guardar-pauta", json=again, headers=TOOL_HEADERS)

    assert response.status_code == 200
    assert "ya estaba pendiente" in response.json()["mensaje"]
    assert db_session.query(Guideline).count() == 1


def test_save_guideline_allows_repeating_a_reviewed_one(client, db_session, voice_session):
    # Una pauta ya revisada (hecha) se puede volver a acordar: no está pendiente.
    old = _previous_guideline(db_session, voice_session, "Caminar veinte minutos")
    old.status = "done"
    db_session.commit()
    body = {"session_id": voice_session.id, "texto": "Caminar veinte minutos"}
    client.post("/tools/guardar-pauta", json=body, headers=TOOL_HEADERS)
    assert db_session.query(Guideline).count() == 2


# --- Sesiones siguientes a un riesgo (SSA-12) -------------------------------------


def _start(client):
    return post_session(client, {"X-Dev-User-Email": "laura@example.com"}).json()[
        "dynamic_variables"
    ]


def test_no_previous_risk(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.COMPLETED
    db_session.commit()
    assert _start(client)["riesgo_previo"] == "no"


def test_risk_in_last_session(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    # El webhook aún no ha llegado (sigue en CREATED), pero la tool ya marcó el riesgo.
    client.post(
        "/tools/registrar-riesgo",
        json={"session_id": voice_session.id, "motivo": "x"},
        headers=TOOL_HEADERS,
    )
    assert _start(client)["riesgo_previo"] == "sí, en la última sesión"


def test_failed_connection_does_not_hide_last_risk(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.COMPLETED
    voice_session.risk_flag = True
    voice_session.started_at = utcnow() - timedelta(days=2)
    # Una sesión que se creó pero nunca llegó a hablar.
    db_session.add(
        VoiceSession(user_id=voice_session.user_id, started_at=utcnow() - timedelta(days=1))
    )
    db_session.commit()
    assert _start(client)["riesgo_previo"] == "sí, en la última sesión"


def test_recent_risk_not_in_last_session(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.COMPLETED
    voice_session.risk_flag = True
    voice_session.started_at = utcnow() - timedelta(days=10)
    db_session.add(
        VoiceSession(
            user_id=voice_session.user_id,
            status=SessionStatus.COMPLETED,
            started_at=utcnow() - timedelta(days=3),
        )
    )
    db_session.commit()
    assert _start(client)["riesgo_previo"] == "sí, en las últimas semanas"


def test_old_risk_is_forgotten(client, db_session, voice_session, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    voice_session.status = SessionStatus.COMPLETED
    voice_session.risk_flag = True
    voice_session.started_at = utcnow() - timedelta(days=45)
    db_session.add(
        VoiceSession(
            user_id=voice_session.user_id,
            status=SessionStatus.COMPLETED,
            started_at=utcnow() - timedelta(days=3),
        )
    )
    db_session.commit()
    assert _start(client)["riesgo_previo"] == "no"


# --- Sin datos de riesgo en la memoria (SSA-49) ---------------------------------


def _risk_payload(session_id: str, riesgo_detectado: bool) -> bytes:
    payload = json.loads(webhook_payload(session_id))
    results = payload["data"]["analysis"]["data_collection_results"]
    results["cosas_a_recordar"]["value"] = (
        "A veces piensa que no quiere seguir viviendo.\nTiene un perro"
    )
    results["riesgo_detectado"]["value"] = riesgo_detectado
    payload["data"]["analysis"]["transcript_summary"] = "Expresó pensamientos suicidas."
    return json.dumps(payload).encode()


def test_risk_from_tool_keeps_no_memory(client, db_session, voice_session):
    # La herramienta marcó el riesgo durante la llamada; el análisis no lo detecta.
    client.post(
        "/tools/registrar-riesgo",
        json={"session_id": voice_session.id, "motivo": "x"},
        headers=TOOL_HEADERS,
    )
    post_webhook(client, _risk_payload(voice_session.id, riesgo_detectado=False))

    db_session.refresh(voice_session)
    assert voice_session.status == SessionStatus.COMPLETED
    assert voice_session.summary == webhooks.RISK_SESSION_SUMMARY
    assert db_session.query(MemoryFact).count() == 0


def test_risk_from_analysis_keeps_no_memory(client, db_session, voice_session):
    # Nadie llamó a la herramienta: el riesgo llega en el mismo webhook.
    post_webhook(client, _risk_payload(voice_session.id, riesgo_detectado=True))

    db_session.refresh(voice_session)
    assert voice_session.risk_flag is True
    assert voice_session.summary == webhooks.RISK_SESSION_SUMMARY
    assert "suicid" not in voice_session.summary
    assert db_session.query(MemoryFact).count() == 0
    assert db_session.query(RiskEvent).one().source == "post_call"


def test_risk_session_keeps_moods(client, db_session, voice_session):
    post_webhook(client, _risk_payload(voice_session.id, riesgo_detectado=True))
    db_session.refresh(voice_session)
    assert (voice_session.mood_start, voice_session.mood_end) == (5, 7)


def test_next_session_after_risk_has_no_risk_details(
    client, db_session, voice_session, monkeypatch
):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    post_webhook(client, _risk_payload(voice_session.id, riesgo_detectado=True))

    variables = _start(client)
    assert variables["riesgo_previo"] == "sí, en la última sesión"
    assert "suicid" not in variables["resumen_previo"]
    assert "seguir viviendo" not in variables["cosas_a_recordar"]


# --- Puerta de crisis en el webhook (ADR-003) -----------------------------------


def _payload_with_transcript(session_id: str, *user_messages: str) -> bytes:
    payload = json.loads(webhook_payload(session_id))
    payload["data"]["transcript"] = [
        {"role": "agent", "message": "Hola, ¿qué tal estás?"},
        *({"role": "user", "message": m} for m in user_messages),
        {"role": "agent", "message": None, "tool_calls": [{"tool_name": "end_call"}]},
    ]
    return json.dumps(payload).encode()


def test_gate_catches_risk_nobody_marked(client, db_session, voice_session):
    # Ni la herramienta ni el análisis marcaron el riesgo: solo lo ve la puerta.
    body = _payload_with_transcript(voice_session.id, "Bien.", "A veces pienso en matarme.")
    post_webhook(client, body)

    db_session.refresh(voice_session)
    assert voice_session.risk_flag is True
    event = db_session.query(RiskEvent).one()
    assert event.source == "gate"
    assert event.reason == "Puerta post-llamada: morir_primera_persona"
    # Una sesión con riesgo no deja resumen del LLM ni recuerdos (SSA-49).
    assert voice_session.summary == webhooks.RISK_SESSION_SUMMARY
    assert db_session.query(MemoryFact).count() == 0


def test_gate_adds_nothing_when_the_tool_marked_risk(client, db_session, voice_session):
    client.post(
        "/tools/registrar-riesgo",
        json={"session_id": voice_session.id, "motivo": "x"},
        headers=TOOL_HEADERS,
    )
    post_webhook(client, _payload_with_transcript(voice_session.id, "Quiero morirme."))
    assert [e.source for e in db_session.query(RiskEvent).all()] == ["tool"]


def test_gate_ignores_harmless_phrases(client, db_session, voice_session):
    body = _payload_with_transcript(
        voice_session.id,
        "Me muero de ganas de que llegue el viernes.",
        "Me hice daño en la rodilla.",
    )
    post_webhook(client, body)

    db_session.refresh(voice_session)
    assert voice_session.risk_flag is False
    assert db_session.query(RiskEvent).count() == 0
