"""
Cliente HTTP desacoplado para GOcuotas API Redirect V1.

Documentación oficial validada:
https://gocuotas-api.stoplight.io/docs/gocuotas/dae8814842a1e-api-redirect-v1

Endpoints oficiales:
- Sandbox:    https://sandbox.gocuotas.com/api_redirect/v1
- Producción: https://www.gocuotas.com/api_redirect/v1

Flujo:
1. POST /authentication -> envía `email` y `password` (API Key activa de la sucursal) y retorna `{"token": "..."}`.
   Se almacena en `django.core.cache` y se renueva automáticamente ante respuestas HTTP 401.
2. POST /checkouts -> envía `amount_in_cents`, `order_reference_id`, `url_success`, `url_failure`,
   `webhook_url`, `email` y `phone_number` (entero opcional). Retorna `{"url_init": "..."}`.
3. GET /orders/{id} (y GET /orders?delivered_start=...&delivered_end=...&order_reference_id=...) ->
   consulta el estado real de la orden (`approved`, `denied`, `undefined`) y su `amount_in_cents`.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)

GOCUOTAS_URLS: dict[str, str] = {
    "sandbox": "https://sandbox.gocuotas.com/api_redirect/v1",
    "prod": "https://www.gocuotas.com/api_redirect/v1",
}

TOKEN_CACHE_TTL_SECONDS = 1800  # 30 minutos para token de corta duración


class GoCuotasError(Exception):
    """Excepción base de errores de integración con GOcuotas."""


class GoCuotasConfigurationError(GoCuotasError):
    """Error cuando faltan GOCUOTAS_EMAIL o la API key activa del entorno."""


class GoCuotasValidationError(GoCuotasError, ValueError):
    """Error de validación de montos o parámetros antes de invocar la API."""


class GoCuotasAuthError(GoCuotasError):
    """Error al autenticar contra POST /authentication en GOcuotas."""


class GoCuotasAPIError(GoCuotasError):
    """Error HTTP o respuesta inesperada devuelta por la API de GOcuotas."""

    def __init__(self, message: str, status_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def monto_a_centavos(monto: Decimal | float | int | str) -> int:
    """Convierte un monto en ARS a centavos enteros exactos (`int(round(total * 100))`)."""
    dec = (Decimal(str(monto)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(dec)


def normalizar_telefono_entero(telefono: str | None) -> int | None:
    """
    Convierte un teléfono libre en un entero apto para el campo `phone_number` (integer)
    de GOcuotas API Redirect V1 (ej. '+54 9 261 456-7890' -> 2614567890).
    """
    if not telefono:
        return None
    digitos = re.sub(r"\D", "", str(telefono))
    if not digitos:
        return None
    if digitos.startswith("549") and len(digitos) > 10:
        digitos = digitos[3:]
    elif digitos.startswith("54") and len(digitos) > 10:
        digitos = digitos[2:]
    if digitos.startswith("0") and len(digitos) > 1:
        digitos = digitos.lstrip("0")
    if len(digitos) < 6:
        return None
    try:
        return int(digitos[:15])
    except ValueError:
        return None


class GoCuotasService:
    """
    Cliente de servicio para GOcuotas API Redirect V1 usando `requests` y `django.core.cache`.
    Nunca expone API keys en logs ni en mensajes de excepción.
    """

    def __init__(self, timeout: int = 15):
        env_raw = getattr(settings, "GOCUOTAS_ENV", None)
        if env_raw is None:
            env_raw = os.getenv("GOCUOTAS_ENV", "sandbox")
        self.env = str(env_raw).strip().lower() or "sandbox"
        if self.env not in GOCUOTAS_URLS:
            self.env = "sandbox"

        self.base_url = GOCUOTAS_URLS[self.env]

        email_raw = getattr(settings, "GOCUOTAS_EMAIL", None)
        if email_raw is None:
            email_raw = os.getenv("GOCUOTAS_EMAIL", "")
        self.email = str(email_raw).strip()

        if self.env == "prod":
            key_raw = getattr(settings, "GOCUOTAS_PROD_API_KEY", None)
            if key_raw is None:
                key_raw = os.getenv("GOCUOTAS_PROD_API_KEY", "")
        else:
            key_raw = getattr(settings, "GOCUOTAS_SANDBOX_API_KEY", None)
            if key_raw is None:
                key_raw = os.getenv("GOCUOTAS_SANDBOX_API_KEY", "")

        self.api_key = str(key_raw).strip()
        self.timeout = timeout

    @property
    def tiene_credenciales(self) -> bool:
        """True si GOCUOTAS_EMAIL y la API key correspondiente a GOCUOTAS_ENV están configurados."""
        return bool(self.email and self.api_key)

    @property
    def cache_key_token(self) -> str:
        return f"gocuotas_bearer_token:{self.env}:{self.email}"

    # ------------------------------------------------------------------
    # 1. Autenticación (POST /authentication)
    # ------------------------------------------------------------------
    def obtener_token(self, force_refresh: bool = False) -> str:
        """
        Obtiene y cachea el Bearer Token desde `POST /authentication` enviando
        `email` y `password` (API Key activa de la sucursal en GOcuotas).
        """
        if not self.tiene_credenciales:
            raise GoCuotasConfigurationError(
                f"Faltan configurar GOCUOTAS_EMAIL o la API key para el entorno '{self.env}'."
            )

        if not force_refresh:
            cached = cache.get(self.cache_key_token)
            if cached:
                return str(cached)

        url = f"{self.base_url}/authentication"
        payload = {
            "email": self.email,
            "password": self.api_key,
        }

        try:
            response = requests.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error(
                "[GOcuotas] Error de conexión al autenticar en entorno '%s' (%s): %s",
                self.env,
                url,
                type(exc).__name__,
            )
            raise GoCuotasAuthError("No se pudo conectar con el servicio de autenticación de GOcuotas.") from exc

        if response.status_code >= 400:
            logger.error(
                "[GOcuotas] Autenticación rechazada en entorno '%s' para usuario '%s' (HTTP %s).",
                self.env,
                self.email,
                response.status_code,
            )
            raise GoCuotasAuthError(
                f"Credenciales rechazadas por GOcuotas (HTTP {response.status_code})."
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise GoCuotasAuthError("Respuesta inválida (no JSON) desde GOcuotas /authentication.") from exc

        token = data.get("token") or data.get("authToken")
        if not token:
            raise GoCuotasAuthError("La respuesta de GOcuotas /authentication no incluyó el campo 'token'.")

        cache.set(self.cache_key_token, str(token), timeout=TOKEN_CACHE_TTL_SECONDS)
        return str(token)

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """
        Ejecuta una petición autenticada con `Authorization: Bearer <token>`.
        Si recibe HTTP 401, invalida el caché, renueva el token una vez y reintenta automáticamente.
        """
        url = f"{self.base_url}/{path.lstrip('/')}"
        token = self.obtener_token(force_refresh=False)
        headers = dict(kwargs.pop("headers", None) or {})
        headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

        try:
            response = requests.request(
                method=method.upper(),
                url=url,
                headers=headers,
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            logger.error(
                "[GOcuotas] Error de red en %s %s: %s",
                method.upper(),
                url,
                type(exc).__name__,
            )
            raise GoCuotasAPIError("Error de red al comunicarse con GOcuotas.") from exc

        if response.status_code == 401:
            logger.info("[GOcuotas] Token expirado (HTTP 401 en %s). Renovando Bearer Token...", path)
            cache.delete(self.cache_key_token)
            nuevo_token = self.obtener_token(force_refresh=True)
            retry_headers = {**headers, "Authorization": f"Bearer {nuevo_token}"}
            try:
                response = requests.request(
                    method=method.upper(),
                    url=url,
                    headers=retry_headers,
                    timeout=self.timeout,
                    **kwargs,
                )
            except requests.RequestException as exc:
                logger.error(
                    "[GOcuotas] Error de red al reintentar %s %s: %s",
                    method.upper(),
                    url,
                    type(exc).__name__,
                )
                raise GoCuotasAPIError("Error de red al reintentar comunicación con GOcuotas.") from exc

        return response

    # ------------------------------------------------------------------
    # 2. Crear Checkout (POST /checkouts)
    # ------------------------------------------------------------------
    def _construir_urls_checkout(self, pedido, request=None) -> tuple[str, str, str]:
        ref = str(pedido.id)
        query_suffix = f"?pedido_id={ref}&order_reference_id={ref}"

        try:
            path_success = reverse("gocuotas_retorno_exitoso") + query_suffix
            path_failure = reverse("gocuotas_retorno_fallido") + query_suffix
            path_webhook = reverse("webhook_gocuotas")
        except Exception:
            path_success = f"/pago/gocuotas/exitoso/{query_suffix}"
            path_failure = f"/pago/gocuotas/fallido/{query_suffix}"
            path_webhook = "/webhooks/gocuotas/"

        if request is not None:
            return (
                request.build_absolute_uri(path_success),
                request.build_absolute_uri(path_failure),
                request.build_absolute_uri(path_webhook),
            )

        base_site = "https://fotografiavitale.com.ar"
        return (
            f"{base_site}{path_success}",
            f"{base_site}{path_failure}",
            f"{base_site}{path_webhook}",
        )

    def crear_checkout(self, pedido, request=None) -> str:
        """
        Crea un recurso checkout en `POST /checkouts` enviando el total del pedido
        (productos + envío) en centavos enteros (`amount_in_cents`), `order_reference_id`,
        `url_success`, `url_failure`, `webhook_url` y datos del comprador (`email`, `phone_number`).
        Retorna la URL de redirección (`url_init`).
        """
        if not pedido or getattr(pedido, "total", None) is None:
            raise GoCuotasValidationError("El pedido debe tener un monto total válido.")

        amount_in_cents = monto_a_centavos(pedido.total)
        if amount_in_cents <= 0:
            raise GoCuotasValidationError(
                f"El monto del pedido en centavos ({amount_in_cents}) debe ser mayor a cero."
            )

        url_success, url_failure, webhook_url = self._construir_urls_checkout(pedido, request=request)
        order_ref = str(pedido.id or pedido.codigo)

        payload: dict[str, Any] = {
            "amount_in_cents": amount_in_cents,
            "order_reference_id": order_ref,
            "url_success": url_success,
            "url_failure": url_failure,
            "webhook_url": webhook_url,
        }

        if getattr(pedido, "email", None):
            payload["email"] = str(pedido.email).strip()

        telefono_int = normalizar_telefono_entero(getattr(pedido, "telefono", None))
        if telefono_int is not None:
            payload["phone_number"] = telefono_int

        response = self._request("POST", "/checkouts", json=payload)

        if response.status_code >= 400:
            logger.error(
                "[GOcuotas] Error HTTP %s al crear checkout para Pedido #%s: %s",
                response.status_code,
                order_ref,
                response.text[:300],
            )
            raise GoCuotasAPIError(
                f"GOcuotas rechazó la creación del checkout (HTTP {response.status_code}).",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise GoCuotasAPIError("Respuesta inválida (no JSON) desde GOcuotas /checkouts.") from exc

        checkout_url = data.get("url_init") or data.get("checkout_url")
        if not checkout_url:
            raise GoCuotasAPIError("GOcuotas /checkouts no devolvió 'url_init'.")

        if getattr(pedido, "pk", None):
            campos_actualizar = ["gocuotas_checkout_url", "actualizado"]
            pedido.gocuotas_checkout_url = str(checkout_url)
            posible_order_id = data.get("order_id") or data.get("id")
            if posible_order_id and not pedido.gocuotas_order_id:
                pedido.gocuotas_order_id = str(posible_order_id)
                campos_actualizar.append("gocuotas_order_id")
            pedido.save(update_fields=campos_actualizar)

        return str(checkout_url)

    # ------------------------------------------------------------------
    # 3. Consultar Orden (GET /orders/{id} y búsqueda por referencia)
    # ------------------------------------------------------------------
    def consultar_orden(self, order_id: str | int) -> dict[str, Any]:
        """
        Consulta el estado real y monto de una orden específica en `GET /orders/{order_id}`.
        """
        oid = str(order_id or "").strip()
        if not oid:
            raise GoCuotasValidationError("El 'order_id' es obligatorio para consultar una orden en GOcuotas.")

        response = self._request("GET", f"/orders/{oid}")

        if response.status_code >= 400:
            logger.error(
                "[GOcuotas] Error HTTP %s al consultar orden '%s': %s",
                response.status_code,
                oid,
                response.text[:300],
            )
            raise GoCuotasAPIError(
                f"No se pudo consultar la orden #{oid} en GOcuotas (HTTP {response.status_code}).",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise GoCuotasAPIError("Respuesta inválida (no JSON) desde GOcuotas /orders/{id}.") from exc

        if not isinstance(data, dict):
            raise GoCuotasAPIError("Formato inesperado al consultar orden en GOcuotas.")

        return data

    def buscar_orden_por_referencia(
        self,
        order_reference_id: str,
        delivered_start: str | None = None,
        delivered_end: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Busca una orden en `GET /orders` filtrando por `order_reference_id`, `delivered_start`
        y `delivered_end` (requeridos por la API Redirect V1).
        """
        ref = str(order_reference_id or "").strip()
        if not ref:
            raise GoCuotasValidationError("El 'order_reference_id' es obligatorio.")

        ahora = timezone.localtime()
        inicio = delivered_start or (ahora - timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
        fin = delivered_end or (ahora + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")

        params = {
            "delivered_start": inicio,
            "delivered_end": fin,
            "order_reference_id": ref,
        }
        response = self._request("GET", "/orders", params=params)
        if response.status_code >= 400:
            logger.warning(
                "[GOcuotas] Consulta GET /orders por order_reference_id='%s' devolvió HTTP %s.",
                ref,
                response.status_code,
            )
            return None

        try:
            data = response.json()
        except ValueError:
            return None

        if isinstance(data, dict) and data.get("id"):
            return data
        if isinstance(data, list) and data:
            for item in data:
                if isinstance(item, dict) and (
                    str(item.get("order_reference_id") or "") == ref or len(data) == 1
                ):
                    return item
        return None
