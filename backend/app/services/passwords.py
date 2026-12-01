"""Reglas de las contraseñas (ADR-004, regla 6).

- Normalización Unicode NFC antes de todo: "ñ" es la misma contraseña escrita desde un móvil
  o desde un PC.
- Entre 15 y 128 caracteres Unicode (contados después de NFC), sin reglas de mayúsculas,
  números o símbolos.
- Se rechazan las que contienen el email o el nombre de la persona.
- Se rechazan las que aparecen en filtraciones públicas (Pwned Passwords, con k-anonimato).
- Se guardan solo como hash Argon2id (`argon2-cffi`, parámetros por defecto de la biblioteca).

Nunca se guarda ni se escribe la contraseña (ni su hash SHA-1) en claro, tampoco en los logs.
"""

import hashlib
import logging
import unicodedata

import httpx
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Argon2id con los parámetros por defecto de argon2-cffi (ADR-002 y ADR-004).
_hasher = PasswordHasher()

MIN_LENGTH = 15
MAX_LENGTH = 128
# Trozos del email o del nombre más cortos que esto no se buscan en la contraseña: un nombre
# como "Al" rechazaría muchas frases normales.
MIN_PERSONAL_FRAGMENT = 3


class PasswordPolicyError(ValueError):
    """La contraseña no cumple las reglas. El mensaje se puede enseñar a la persona."""


def normalize(password: str) -> str:
    return unicodedata.normalize("NFC", password)


def validate_new_password(password: str, *, email: str, display_name: str) -> str:
    """Comprueba una contraseña nueva y la devuelve normalizada (NFC).

    Lanza PasswordPolicyError si no cumple alguna regla.
    """
    normalized = normalize(password)
    length = len(normalized)
    if length < MIN_LENGTH:
        raise PasswordPolicyError(
            f"La contraseña debe tener al menos {MIN_LENGTH} caracteres. "
            "Prueba con una frase de tres o cuatro palabras."
        )
    if length > MAX_LENGTH:
        raise PasswordPolicyError(f"La contraseña no puede tener más de {MAX_LENGTH} caracteres.")

    folded = normalized.casefold()
    personal = {email, email.split("@")[0], display_name}
    for fragment in personal:
        fragment = normalize(fragment.strip()).casefold()
        if len(fragment) >= MIN_PERSONAL_FRAGMENT and fragment in folded:
            raise PasswordPolicyError("La contraseña no puede contener tu email ni tu nombre.")

    if is_pwned(normalized):
        raise PasswordPolicyError(
            "Esa contraseña aparece en filtraciones de datos públicas. Elige otra."
        )
    return normalized


def _fetch_range(prefix: str) -> str:
    """Pide a Pwned Passwords los sufijos de los hashes SHA-1 que empiezan por `prefix`.

    Solo salen del servidor los 5 primeros caracteres del hash, nunca la contraseña.
    `Add-Padding` hace que todas las respuestas midan parecido, para que su tamaño no dé
    pistas a quien observe el tráfico.
    """
    response = httpx.get(
        f"{get_settings().pwned_passwords_api_base}/range/{prefix}",
        headers={"Add-Padding": "true"},
        timeout=3.0,
    )
    response.raise_for_status()
    return response.text


def is_pwned(normalized_password: str) -> bool:
    """True si la contraseña aparece en filtraciones públicas.

    Si la API no responde, se acepta la contraseña y se registra en el log (ADR-004).
    """
    digest = hashlib.sha1(normalized_password.encode(), usedforsecurity=False).hexdigest().upper()
    prefix, suffix = digest[:5], digest[5:]
    try:
        body = _fetch_range(prefix)
    except httpx.HTTPError as exc:
        logger.warning(
            "Pwned Passwords no responde (%s); se acepta la contraseña sin comprobarla",
            type(exc).__name__,
        )
        return False

    for line in body.splitlines():
        candidate, _, count = line.strip().partition(":")
        # Las líneas de relleno (Add-Padding) tienen contador 0.
        if candidate == suffix and count.strip() not in ("", "0"):
            return True
    return False


def hash_password(password: str) -> str:
    """Hash Argon2id de la contraseña normalizada (NFC). Es lo único que se guarda."""
    return _hasher.hash(normalize(password))


def verify_password(password_hash: str, password: str) -> bool:
    """True si la contraseña (normalizada con NFC) corresponde al hash guardado."""
    try:
        return _hasher.verify(password_hash, normalize(password))
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """True si el hash se hizo con otros parámetros: se rehace al entrar (ADR-004, regla 6)."""
    return _hasher.check_needs_rehash(password_hash)


# Hash de una contraseña que nadie conoce. Cuando el email no existe, se verifica contra él
# para que la respuesta tarde lo mismo que con una cuenta real (ADR-004, regla 9).
_DUMMY_HASH = _hasher.hash("tera-pi: hash de prueba para igualar el tiempo de respuesta")


def verify_dummy(password: str) -> None:
    verify_password(_DUMMY_HASH, password)
