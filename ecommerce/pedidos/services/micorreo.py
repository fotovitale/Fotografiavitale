"""Reexportación de MiCorreoService dentro de pedidos.services por conveniencia."""
from services.micorreo import (
    MICORREO_URLS,
    PROVINCIAS_MICORREO,
    MiCorreoAPIError,
    MiCorreoAuthError,
    MiCorreoConfigurationError,
    MiCorreoError,
    MiCorreoService,
    MiCorreoValidationError,
    inferir_provincia_por_cp,
    limpiar_codigo_postal,
)

__all__ = [
    "MICORREO_URLS",
    "PROVINCIAS_MICORREO",
    "MiCorreoAPIError",
    "MiCorreoAuthError",
    "MiCorreoConfigurationError",
    "MiCorreoError",
    "MiCorreoService",
    "MiCorreoValidationError",
    "inferir_provincia_por_cp",
    "limpiar_codigo_postal",
]
