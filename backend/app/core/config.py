"""Configuración de la aplicación, leída de variables de entorno (o del fichero .env).

Los secretos no tienen valor por defecto a propósito: si falta alguno, la aplicación
no arranca. Es mejor fallar al inicio que descubrirlo en mitad de una sesión.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: Literal["local", "production"] = "local"

    # Base de datos (MySQL 8.4). Ejemplo:
    # mysql+pymysql://terapiapp:CONTRASEÑA@127.0.0.1:3306/terapi?charset=utf8mb4
    database_url: str

    # Una o varias claves Fernet separadas por comas. La primera cifra; todas descifran.
    data_encryption_key: SecretStr

    # ElevenLabs
    elevenlabs_api_key: SecretStr
    elevenlabs_agent_id: str
    elevenlabs_webhook_secret: SecretStr
    elevenlabs_api_base: str = "https://api.elevenlabs.io"

    # Secreto que el agente envía en la cabecera X-Tool-Secret al llamar a las server tools.
    tools_shared_secret: SecretStr

    # Orígenes permitidos para el frontend (CORS), separados por comas. Las peticiones que
    # cambian datos en /api/* exigen un Origin de esta lista (ADR-004, regla 2).
    cors_origins: str = "http://localhost:4200"

    # Versión de los textos legales (términos, privacidad, datos de salud) que se aceptan al
    # registrarse. Se guarda en cada consentimiento.
    consent_version: str

    # API de contraseñas filtradas (ADR-004, regla 6).
    pwned_passwords_api_base: str = "https://api.pwnedpasswords.com"

    # Dirección del frontend. Los enlaces de los emails (verificar, restablecer) abren aquí.
    frontend_base_url: str = "http://localhost:4200"

    # Emails (ADR-004, regla 10). "console" solo escribe el email en el log (desarrollo);
    # "scaleway" lo envía con Scaleway Transactional Email.
    email_backend: Literal["console", "scaleway"] = "console"
    email_from_address: str = "no-responder@tera-pi.pygmalion.cloud"
    email_from_name: str = "Tera-pi"
    scaleway_secret_key: SecretStr | None = None
    scaleway_project_id: str = ""
    scaleway_region: str = "fr-par"
    scaleway_api_base: str = "https://api.scaleway.com"

    # TEMPORAL hasta el ADR de autenticación: permite identificar al usuario con la cabecera
    # X-Dev-User-Email. Nunca debe estar activo con usuarios reales.
    allow_dev_auth: bool = False
    # Emails (separados por comas) que pueden usar ese login de prueba. Obligatorio en
    # producción: sin esta lista, cualquiera que conozca la URL podría abrir sesiones y
    # gastar los minutos de ElevenLabs.
    dev_auth_allowed_emails: str = ""
    # Token que debe acompañar a X-Dev-User-Email en la cabecera X-Dev-Token. El email solo
    # dice quién eres; el token demuestra que eres tú. Obligatorio en producción.
    dev_auth_token: SecretStr | None = None
    # Nombre con el que el agente llama al usuario del login de prueba. Si está vacío, se usa
    # la parte del email antes de la @. Desaparecerá con el registro de verdad.
    dev_auth_display_name: str = ""

    # Cuántas sesiones anteriores y cuántos recuerdos se pasan al agente.
    memory_previous_sessions: int = 3
    memory_max_facts: int = 10
    # Días durante los que un riesgo registrado sigue cambiando el comportamiento del agente
    # (docs/protocolo-crisis.md, "Sesiones siguientes").
    memory_risk_days: int = 30

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def dev_auth_allowed_email_set(self) -> frozenset[str]:
        return frozenset(
            e.strip().lower() for e in self.dev_auth_allowed_emails.split(",") if e.strip()
        )

    @model_validator(mode="after")
    def _dev_auth_needs_allowlist_in_production(self) -> "Settings":
        if self.environment != "production" or not self.allow_dev_auth:
            return self
        if not self.dev_auth_allowed_email_set:
            raise ValueError(
                "En producción, ALLOW_DEV_AUTH=true exige DEV_AUTH_ALLOWED_EMAILS "
                "con al menos un email"
            )
        token = self.dev_auth_token.get_secret_value() if self.dev_auth_token else ""
        if len(token) < 32:
            raise ValueError(
                "En producción, ALLOW_DEV_AUTH=true exige DEV_AUTH_TOKEN de 32 caracteres o más"
            )
        return self

    @model_validator(mode="after")
    def _real_email_in_production(self) -> "Settings":
        if self.environment != "production":
            return self
        if self.email_backend != "scaleway":
            raise ValueError("En producción, EMAIL_BACKEND tiene que ser scaleway")
        key = self.scaleway_secret_key.get_secret_value() if self.scaleway_secret_key else ""
        if not key or not self.scaleway_project_id:
            raise ValueError(
                "En producción, EMAIL_BACKEND=scaleway exige SCALEWAY_SECRET_KEY "
                "y SCALEWAY_PROJECT_ID"
            )
        if not self.frontend_base_url.startswith("https://"):
            raise ValueError("En producción, FRONTEND_BASE_URL tiene que empezar por https://")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
