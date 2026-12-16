from __future__ import annotations


class LLMError(Exception):
    """Excepción base para la capa de proveedores LLM."""


# -----------------------------------------------------------------------------
# Errores de entrada y configuración (NO se reintentan — C3)
# -----------------------------------------------------------------------------

class ProviderConfigurationError(LLMError):
    """Credenciales faltantes, inválidas o configuración incorrecta del proveedor."""

    def __init__(self, message: str = "Configuración o credenciales inválidas"):
        super().__init__(message)


class InvalidRequestError(LLMError):
    """Solicitud o parámetro inválido enviado al proveedor."""

    def __init__(self, message: str = "Input inválido"):
        super().__init__(message)


class EmptyPromptError(InvalidRequestError):
    """El mensaje del usuario está vacío o solo contiene espacios."""

    def __init__(self, message: str = "El prompt del usuario no puede estar vacío"):
        super().__init__(message)


class TypePromptError(InvalidRequestError):
    """El mensaje del usuario no es una cadena de texto."""

    def __init__(self, message: str = "El prompt del usuario debe ser de tipo String"):
        super().__init__(message)


class ShorterLenghtPromptError(InvalidRequestError):
    """El mensaje del usuario es más corto que el mínimo permitido."""

    def __init__(self, message: str = "El prompt del usuario es demasiado corto"):
        super().__init__(message)


class LongerLenghtPromptError(InvalidRequestError):
    """El mensaje del usuario excede el máximo de caracteres permitido."""

    def __init__(self, message: str = "El prompt del usuario es demasiado largo"):
        super().__init__(message)


class TemperatureLimitsError(InvalidRequestError):
    """La temperatura está fuera del rango válido [0, 2]."""

    def __init__(self, message: str = "La temperatura debe estar entre 0 y 2"):
        super().__init__(message)


class TemperatureTypeError(InvalidRequestError):
    """La temperatura no es un valor numérico."""

    def __init__(self, message: str = "La temperatura debe ser un número"):
        super().__init__(message)


class InvalidProviderResponseError(LLMError):
    """El proveedor respondió, pero la salida no cumple el contrato esperado."""

    def __init__(
        self,
        message: str = "El proveedor respondió, pero no cumplió el contrato",
    ):
        super().__init__(message)


class EmptyRespondError(InvalidProviderResponseError):
    """El proveedor devolvió una respuesta vacía."""

    def __init__(self, message: str = "La respuesta del modelo es vacía (None)"):
        super().__init__(message)


class PartialStreamError(LLMError):
    """El stream falló después de haber emitido fragmentos parciales."""

    def __init__(
        self,
        message: str = "El stream falló después de emitir contenido.",
    ):
        super().__init__(message)


# -----------------------------------------------------------------------------
# Errores transitorios (SÍ admiten retry limitado con backoff — C3)
# -----------------------------------------------------------------------------

class TransientProviderError(LLMError):
    """Falla temporal del proveedor (5xx, caída de red). Puede reintentarse."""

    def __init__(self, message: str = "Falla temporal del proveedor"):
        super().__init__(message)


class RateLimitError(TransientProviderError):
    """Límite temporal de tasa o cuota (HTTP 429)."""

    def __init__(self, message: str = "Límite temporal de uso"):
        super().__init__(message)


class ProviderTimeoutError(TransientProviderError):
    """La llamada al proveedor superó el timeout configurado."""

    def __init__(self, message: str = "La llamada superó el tiempo permitido"):
        super().__init__(message)


RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    RateLimitError,
    ProviderTimeoutError,
    TransientProviderError,
)