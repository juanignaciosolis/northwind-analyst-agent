from __future__ import annotations

import re

from src.utils.errors import (
    EmptyPromptError,
    LongerLenghtPromptError,
    ShorterLenghtPromptError,
    TemperatureLimitsError,
    TemperatureTypeError,
    TypePromptError,
)

SHORT_ACK_TOKENS = {
    "si",
    "sí",
    "no",
    "ok",
    "dale",
    "bueno",
    "bien",
    "claro",
    "exacto",
    "correcto",
    "listo",
    "va",
    "nope",
    "nop",
}

MIN_PROMPT_LENGTH = 1
MAX_PROMPT_LENGTH = 5000

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def validate_user_message(mensaje: str) -> str:
    """Valida tipo, longitud y limpia caracteres de control de un mensaje de usuario (C2)."""
    if mensaje is None:
        raise EmptyPromptError()
    if not isinstance(mensaje, str):
        raise TypePromptError()

    # Remueve caracteres de control sin alterar el contenido semántico
    clean_message = _CONTROL_CHARS_RE.sub("", mensaje).strip()
    if not clean_message:
        raise EmptyPromptError()

    normalized_short = re.sub(r"[.!,?¡¿]+$", "", clean_message.lower()).strip()
    is_short_ack = normalized_short in SHORT_ACK_TOKENS

    if not is_short_ack and len(clean_message) < MIN_PROMPT_LENGTH:
        raise ShorterLenghtPromptError()

    if len(clean_message) >= MAX_PROMPT_LENGTH:
        raise LongerLenghtPromptError()

    return clean_message


def validate_temperature(temperature: float | int) -> float:
    """Valida que la temperatura sea numérica y esté dentro de [0.0, 2.0]."""
    if isinstance(temperature, bool) or not isinstance(temperature, (float, int)):
        raise TemperatureTypeError()

    if temperature < 0 or temperature > 2:
        raise TemperatureLimitsError()

    return float(temperature)


# Aliases de compatibilidad
message_validator = validate_user_message
temperature_validator = validate_temperature