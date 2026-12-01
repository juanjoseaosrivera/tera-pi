"""Sender de Scaleway Transactional Email (TEM), por su API HTTP.

POST {api_base}/transactional-email/v1alpha1/regions/{region}/emails
con la clave secreta en la cabecera X-Auth-Token. La región es fr-par (París), la misma que
la VPS.
"""

import httpx

from app.core.config import Settings
from app.services.email import EmailError, EmailMessage


class ScalewayEmailSender:
    def __init__(
        self,
        *,
        secret_key: str,
        project_id: str,
        region: str,
        from_address: str,
        from_name: str,
        api_base: str = "https://api.scaleway.com",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = f"{api_base}/transactional-email/v1alpha1/regions/{region}/emails"
        self._secret_key = secret_key
        self._project_id = project_id
        self._from = {"email": from_address, "name": from_name}
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings) -> "ScalewayEmailSender":
        key = (
            settings.scaleway_secret_key.get_secret_value() if settings.scaleway_secret_key else ""
        )
        return cls(
            secret_key=key,
            project_id=settings.scaleway_project_id,
            region=settings.scaleway_region,
            from_address=settings.email_from_address,
            from_name=settings.email_from_name,
            api_base=settings.scaleway_api_base,
        )

    def send(self, message: EmailMessage) -> None:
        body = {
            "from": self._from,
            "to": [{"email": message.to}],
            "subject": message.subject,
            "text": message.text,
            "project_id": self._project_id,
        }
        try:
            with httpx.Client(transport=self._transport, timeout=10.0) as client:
                response = client.post(
                    self._url, json=body, headers={"X-Auth-Token": self._secret_key}
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Solo el código: la respuesta podría repetir la dirección de destino.
            raise EmailError(f"Scaleway respondió {exc.response.status_code}") from None
        except httpx.HTTPError as exc:
            raise EmailError(f"Scaleway no responde ({type(exc).__name__})") from None
