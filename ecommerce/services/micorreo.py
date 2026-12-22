"""
Cliente oficial para la API MiCorreo v1 de Correo Argentino.

Implementa estrictamente la especificación técnica de Correo Argentino - API MiCorreo:
1. Autenticación HTTP Basic Auth (`POST /token`) con almacenamiento de JWT en caché de Django.
2. Cotización de paquetes (`POST /rates/packages`) con validación de peso (1..50000 g) y suma de lados (<= 300 cm).
3. Consulta de sucursales activas con disponibilidad de retiro (`GET /agencies`).
4. Importación de órdenes pagas (`POST /shipping/import`) para entrega en Domicilio (`D`) o Sucursal (`S`).
5. Seguimiento de envíos (`GET /shipping/tracking`) por `shippingId`.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

# URLs oficiales según entorno MiCorreo
MICORREO_URLS = {
    "test": "https://apitest.correoargentino.com.ar/micorreo/v1",
    "prod": "https://api.correoargentino.com.ar/micorreo/v1",
}

# Tabla oficial de códigos de provincia de 1 letra (Manual API MiCorreo / ISO 3166-2:AR)
PROVINCIAS_MICORREO: dict[str, str] = {
    "A": "Salta",
    "B": "Buenos Aires",
    "C": "Ciudad Autónoma de Buenos Aires",
    "D": "San Luis",
    "E": "Entre Ríos",
    "F": "La Rioja",
    "G": "Santiago del Estero",
    "H": "Chaco",
    "J": "San Juan",
    "K": "Catamarca",
    "L": "La Pampa",
    "M": "Mendoza",
    "N": "Misiones",
    "P": "Formosa",
    "Q": "Neuquén",
    "R": "Río Negro",
    "S": "Santa Fe",
    "T": "Tucumán",
    "U": "Chubut",
    "V": "Tierra del Fuego",
    "W": "Corrientes",
    "X": "Córdoba",
    "Y": "Jujuy",
    "Z": "Santa Cruz",
}

PESO_MIN_GRAMOS = 1
PESO_MAX_GRAMOS = 50000
SUMA_LADOS_MAX_CM = 300
TOKEN_SAFETY_MARGIN_SECONDS = 300  # 5 minutos antes de expires
TOKEN_DEFAULT_TTL_SECONDS = 3300


class MiCorreoError(Exception):
    """Excepción base de errores de integración con MiCorreo."""


class MiCorreoValidationError(MiCorreoError, ValueError):
    """Error de validación previa (peso, medidas, código postal o sucursal)."""


class MiCorreoConfigurationError(MiCorreoError):
    """Error cuando faltan credenciales obligatorias para operaciones productivas."""


class MiCorreoAuthError(MiCorreoError):
    """Error de autenticación frente a POST /token."""


class MiCorreoAPIError(MiCorreoError):
    """Error HTTP o de respuesta inválida devuelto por la API de MiCorreo."""

    def __init__(self, message: str, status_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def limpiar_codigo_postal(cp: str) -> str:
    """
    Normaliza un código postal argentino al formato numérico de 4 dígitos
    esperado por MiCorreo (ej. 'M5570ABC' -> '5570', '5570' -> '5570').
    """
    valor = str(cp or "").strip().upper()
    digitos = "".join(ch for ch in valor if ch.isdigit())
    if len(digitos) >= 4:
        return digitos[:4]
    return digitos


def inferir_provincia_por_cp(cp: str) -> str:
    """
    Infiere el código de provincia de 1 letra a partir de un CPA (ej. 'M5570')
    o del rango numérico del código postal argentino como respaldo.
    """
    valor = str(cp or "").strip().upper()
    if valor and valor[0].isalpha() and valor[0] in PROVINCIAS_MICORREO:
        return valor[0]

    cp_num_str = limpiar_codigo_postal(valor)
    if not cp_num_str.isdigit():
        return "M"
    n = int(cp_num_str)

    if 1000 <= n <= 1499:
        return "C"
    if 1600 <= n <= 1999 or 2700 <= n <= 2999 or 6000 <= n <= 6299 or 6400 <= n <= 6799 or 7000 <= n <= 8199:
        return "B"
    if 2000 <= n <= 2699 or 3000 <= n <= 3099 or 3550 <= n <= 3599:
        return "S"
    if 3100 <= n <= 3299:
        return "E"
    if 3300 <= n <= 3399:
        return "N"
    if 3400 <= n <= 3499:
        return "W"
    if 3500 <= n <= 3549 or 3700 <= n <= 3799:
        return "H"
    if 3600 <= n <= 3699:
        return "P"
    if 4000 <= n <= 4199:
        return "T"
    if 4200 <= n <= 4399:
        return "G"
    if 4400 <= n <= 4599:
        return "A"
    if 4600 <= n <= 4699:
        return "Y"
    if 4700 <= n <= 4799:
        return "K"
    if 5000 <= n <= 5299 or 5800 <= n <= 5999:
        return "X"
    if 5300 <= n <= 5399:
        return "F"
    if 5400 <= n <= 5499:
        return "J"
    if 5500 <= n <= 5699:
        return "M"
    if 5700 <= n <= 5799:
        return "D"
    if 6300 <= n <= 6399 or 8200 <= n <= 8299:
        return "L"
    if 8300 <= n <= 8399:
        return "Q"
    if 8400 <= n <= 8599:
        return "R"
    if 9000 <= n <= 9299:
        return "U"
    if 9300 <= n <= 9399:
        return "Z"
    if 9400 <= n <= 9499:
        return "V"
    return "M"


def _separar_piso_depto(piso_depto: str) -> tuple[str, str]:
    """
    Extrae floor y apartment (máx. 3 caracteres c/u según validación de MiCorreo)
    a partir de un texto libre como 'Piso 2 Depto B' o '2B'.
    """
    texto = str(piso_depto or "").strip()
    if not texto:
        return "", ""

    limpio = re.sub(r"(?i)\b(piso|p\.|depto|dpto|dto|d\.)\b", " ", texto)
    partes = [p.strip() for p in limpio.split() if p.strip()]
    if len(partes) >= 2:
        return partes[0][:3], partes[1][:3]
    if len(partes) == 1:
        token = partes[0]
        match = re.match(r"^(\d+)([A-Za-z]+)$", token)
        if match:
            return match.group(1)[:3], match.group(2)[:3]
        return token[:3], ""
    return "", ""


class MiCorreoService:
    """
    Cliente de servicio para la API MiCorreo de Correo Argentino.
    Utiliza `requests` y `django.core.cache` para reutilizar el JWT hasta minutos antes de su expiración.
    """

    def __init__(self, timeout: int = 12):
        env_raw = getattr(settings, "MICORREO_ENV", None)
        if env_raw is None:
            env_raw = os.getenv("MICORREO_ENV", "test")
        self.env = str(env_raw).strip().lower() or "test"
        if self.env not in MICORREO_URLS:
            self.env = "test"

        self.base_url = MICORREO_URLS[self.env]

        user_raw = getattr(settings, "MICORREO_USER", None)
        if user_raw is None:
            user_raw = os.getenv("MICORREO_USER", "")
        self.user = str(user_raw).strip()

        pass_raw = getattr(settings, "MICORREO_PASSWORD", None)
        if pass_raw is None:
            pass_raw = os.getenv("MICORREO_PASSWORD", "")
        self.password = str(pass_raw).strip()

        cust_raw = getattr(settings, "MICORREO_CUSTOMER_ID", None)
        if cust_raw is None:
            cust_raw = os.getenv("MICORREO_CUSTOMER_ID", "0002017156")
        self.customer_id = str(cust_raw).strip() or "0002017156"

        cp_raw = getattr(settings, "MICORREO_ORIGIN_CP", None)
        if cp_raw is None:
            cp_raw = os.getenv("MICORREO_ORIGIN_CP", "5570")
        self.origin_cp = limpiar_codigo_postal(str(cp_raw).strip() or "5570") or "5570"

        self.timeout = timeout

    @property
    def tiene_credenciales(self) -> bool:
        """Indica si MICORREO_USER y MICORREO_PASSWORD están definidos."""
        return bool(self.user and self.password)

    @property
    def cache_key_token(self) -> str:
        return f"micorreo_jwt_token:{self.env}:{self.user}"

    # ------------------------------------------------------------------
    # 1. Autenticación (POST /token)
    # ------------------------------------------------------------------
    def _calcular_ttl_token(self, expires_str: str | None) -> int:
        """
        Calcula los segundos de vida en caché restando un margen de seguridad
        (5 minutos) respecto al campo `expires` devuelto por MiCorreo.
        """
        if not expires_str:
            return TOKEN_DEFAULT_TTL_SECONDS

        texto = str(expires_str).strip()
        dt_exp = None

        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt_exp = datetime.strptime(texto, fmt)
                break
            except ValueError:
                continue

        if dt_exp is None:
            try:
                dt_exp = datetime.fromisoformat(texto.replace("Z", "+00:00"))
            except ValueError:
                return TOKEN_DEFAULT_TTL_SECONDS

        ahora = timezone.now()
        if timezone.is_naive(dt_exp):
            tz_actual = timezone.get_current_timezone()
            dt_exp = timezone.make_aware(dt_exp, tz_actual)

        restante = (dt_exp - ahora).total_seconds()
        if restante > TOKEN_SAFETY_MARGIN_SECONDS + 30:
            return int(restante - TOKEN_SAFETY_MARGIN_SECONDS)
        if restante > 60:
            return int(restante - 30)
        if restante > 5:
            return int(restante)
        return TOKEN_DEFAULT_TTL_SECONDS

    def obtener_token(self, force_refresh: bool = False) -> str:
        """
        Obtiene un JWT válido desde caché o autenticando vía HTTP Basic Auth contra `POST /token`.
        """
        if not self.tiene_credenciales:
            raise MiCorreoConfigurationError(
                "Las credenciales MICORREO_USER y MICORREO_PASSWORD no están configuradas."
            )

        if not force_refresh:
            cached = cache.get(self.cache_key_token)
            if cached:
                return str(cached)

        url = f"{self.base_url}/token"
        try:
            response = requests.post(
                url,
                auth=(self.user, self.password),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error("[MiCorreo] Error de red en POST /token: %s", exc)
            raise MiCorreoAuthError(f"No se pudo conectar con MiCorreo (/token): {exc}") from exc

        if response.status_code >= 400:
            logger.error(
                "[MiCorreo] Error HTTP %s en POST /token: %s",
                response.status_code,
                response.text,
            )
            raise MiCorreoAuthError(
                f"Autenticación rechazada por MiCorreo (HTTP {response.status_code})."
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise MiCorreoAuthError("Respuesta inválida (no JSON) desde MiCorreo /token.") from exc

        token = data.get("token")
        if not token:
            raise MiCorreoAuthError("La respuesta de MiCorreo /token no incluyó el campo 'token'.")

        expires_raw = data.get("expires") or data.get("expire")
        ttl = self._calcular_ttl_token(expires_raw)
        cache.set(self.cache_key_token, token, timeout=ttl)
        return str(token)

    def _headers_auth(self, token: str | None = None) -> dict[str, str]:
        jwt_token = token or self.obtener_token()
        return {
            "Authorization": f"Bearer {jwt_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    # ------------------------------------------------------------------
    # 2. Validación de pesos y medidas + Cotización (POST /rates/packages)
    # ------------------------------------------------------------------
    @staticmethod
    def validar_paquetes(items: list[dict[str, Any]]) -> list[dict[str, int]]:
        """
        Valida y normaliza la lista de ítems (`quantity`, `weight`, `height`, `width`, `length`):
        - Peso entre 1 y 50000 g (unitario y total).
        - Suma de lados (height + width + length) <= 300 cm y cada lado >= 1 cm.
        """
        if not items or not isinstance(items, list):
            raise MiCorreoValidationError("Se requiere al menos un ítem para cotizar el envío.")

        normalizados: list[dict[str, int]] = []
        peso_acumulado = 0

        for idx, raw in enumerate(items, start=1):
            try:
                quantity = int(raw.get("quantity", 1))
                weight = int(raw.get("weight"))
                height = int(raw.get("height"))
                width = int(raw.get("width"))
                length = int(raw.get("length"))
            except (TypeError, ValueError) as exc:
                raise MiCorreoValidationError(
                    f"El ítem #{idx} contiene dimensiones o peso no numéricos."
                ) from exc

            if quantity < 1:
                raise MiCorreoValidationError(f"La cantidad del ítem #{idx} debe ser al menos 1.")

            if weight < PESO_MIN_GRAMOS or weight > PESO_MAX_GRAMOS:
                raise MiCorreoValidationError(
                    f"El peso del ítem #{idx} ({weight} g) debe estar entre {PESO_MIN_GRAMOS} y {PESO_MAX_GRAMOS} g."
                )

            if height < 1 or width < 1 or length < 1:
                raise MiCorreoValidationError(
                    f"Las medidas del ítem #{idx} deben ser mayores o iguales a 1 cm."
                )

            suma_lados = height + width + length
            if suma_lados > SUMA_LADOS_MAX_CM:
                raise MiCorreoValidationError(
                    f"La suma de lados del ítem #{idx} ({suma_lados} cm) supera el máximo permitido de {SUMA_LADOS_MAX_CM} cm."
                )

            peso_acumulado += weight * quantity
            normalizados.append(
                {
                    "quantity": quantity,
                    "weight": weight,
                    "height": height,
                    "width": width,
                    "length": length,
                }
            )

        if peso_acumulado < PESO_MIN_GRAMOS or peso_acumulado > PESO_MAX_GRAMOS:
            raise MiCorreoValidationError(
                f"El peso total del envío ({peso_acumulado} g) debe estar entre {PESO_MIN_GRAMOS} y {PESO_MAX_GRAMOS} g."
            )

        return normalizados

    def cotizar(
        self,
        cp_destino: str,
        items: list[dict[str, Any]],
        cp_origen: str | None = None,
        delivered_type: str | None = None,
    ) -> dict[str, Any]:
        """
        Cotiza un carrito en `POST /rates/packages`.
        Envía `deliveredType: null` por defecto para obtener tanto Domicilio (`D`) como Sucursal (`S`).
        Si no hay credenciales configuradas, retorna tarifas estimadas limpias en modo simulado.
        """
        destino = limpiar_codigo_postal(cp_destino)
        if not destino or len(destino) < 4:
            raise MiCorreoValidationError("El código postal de destino debe tener al menos 4 dígitos.")

        origen = limpiar_codigo_postal(cp_origen) if cp_origen else self.origin_cp
        paquetes = self.validar_paquetes(items)

        # Fallback limpio (modo simulado) si aún no están cargadas las credenciales en .env
        if not self.tiene_credenciales:
            peso_total_g = sum(p["weight"] * p["quantity"] for p in paquetes)
            recargo_peso = max(0, (peso_total_g - 1000) // 1000) * 800
            precio_domicilio = float(5000 + recargo_peso)
            precio_sucursal = float(3800 + recargo_peso)
            rates_mock = [
                {
                    "deliveredType": "D",
                    "productType": "CP",
                    "productName": "Correo Argentino Clásico a Domicilio",
                    "price": precio_domicilio,
                    "deliveryTimeMin": "3",
                    "deliveryTimeMax": "6",
                },
                {
                    "deliveredType": "S",
                    "productType": "CP",
                    "productName": "Correo Argentino Clásico a Sucursal",
                    "price": precio_sucursal,
                    "deliveryTimeMin": "3",
                    "deliveryTimeMax": "5",
                },
            ]
            if delivered_type in ("D", "S"):
                rates_mock = [r for r in rates_mock if r["deliveredType"] == delivered_type]

            return {
                "modo": "simulado",
                "customerId": self.customer_id,
                "cp_origen": origen,
                "cp_destino": destino,
                "validTo": None,
                "rates": rates_mock,
            }

        url = f"{self.base_url}/rates/packages"
        payload = {
            "customerId": self.customer_id,
            "postalCodeOrigin": origen,
            "postalCodeDestination": destino,
            "deliveredType": delivered_type,  # None -> JSON null (obtiene D y S en 1 request)
            "dimensions": paquetes,
        }

        try:
            response = requests.post(
                url,
                json=payload,
                headers=self._headers_auth(),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error("[MiCorreo] Error de red en POST /rates/packages: %s", exc)
            raise MiCorreoAPIError(f"Error de conexión al cotizar con MiCorreo: {exc}") from exc

        if response.status_code >= 400:
            logger.error(
                "[MiCorreo] Error HTTP %s en POST /rates/packages: %s",
                response.status_code,
                response.text,
            )
            raise MiCorreoAPIError(
                f"MiCorreo rechazó la cotización (HTTP {response.status_code}).",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise MiCorreoAPIError("Respuesta no JSON desde MiCorreo /rates/packages.") from exc

        return {
            "modo": self.env,
            "customerId": data.get("customerId", self.customer_id),
            "cp_origen": origen,
            "cp_destino": destino,
            "validTo": data.get("validTo"),
            "rates": data.get("rates") or [],
        }

    # ------------------------------------------------------------------
    # 3. Sucursales (GET /agencies)
    # ------------------------------------------------------------------
    def obtener_sucursales(
        self,
        province_code: str,
        customer_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Consulta `GET /agencies` filtrando por `provinceCode` (1 letra del manual) y `customerId`.
        Devuelve únicamente sucursales activas con `services.pickupAvailability == True`.
        """
        code = str(province_code or "").strip().upper()
        if len(code) != 1 or code not in PROVINCIAS_MICORREO:
            raise MiCorreoValidationError(
                f"Código de provincia inválido '{province_code}'. Debe ser una letra válida del manual (ej. 'M' para Mendoza)."
            )

        cid = str(customer_id or self.customer_id).strip()

        # Fallback limpio cuando no hay credenciales en .env
        if not self.tiene_credenciales:
            nombre_prov = PROVINCIAS_MICORREO[code]
            if code == "M":
                return [
                    {
                        "code": "M5570",
                        "name": "San Martín (Mendoza)",
                        "status": "ACTIVE",
                        "services": {"packageReception": True, "pickupAvailability": True},
                        "location": {
                            "address": {
                                "streetName": "9 de Julio",
                                "streetNumber": "250",
                                "locality": "San Martín",
                                "city": "San Martín",
                                "province": nombre_prov,
                                "provinceCode": code,
                                "postalCode": "5570",
                            }
                        },
                    },
                    {
                        "code": "M5500",
                        "name": "Mendoza Centro",
                        "status": "ACTIVE",
                        "services": {"packageReception": True, "pickupAvailability": True},
                        "location": {
                            "address": {
                                "streetName": "Av. San Martín",
                                "streetNumber": "698",
                                "locality": "Ciudad de Mendoza",
                                "city": "Mendoza",
                                "province": nombre_prov,
                                "provinceCode": code,
                                "postalCode": "5500",
                            }
                        },
                    },
                ]
            return [
                {
                    "code": f"{code}0001",
                    "name": f"Sucursal Central {nombre_prov}",
                    "status": "ACTIVE",
                    "services": {"packageReception": True, "pickupAvailability": True},
                    "location": {
                        "address": {
                            "streetName": "Av. Principal",
                            "streetNumber": "100",
                            "locality": nombre_prov,
                            "city": nombre_prov,
                            "province": nombre_prov,
                            "provinceCode": code,
                            "postalCode": "",
                        }
                    },
                }
            ]

        url = f"{self.base_url}/agencies"
        params = {
            "customerId": cid,
            "provinceCode": code,
        }

        try:
            response = requests.get(
                url,
                params=params,
                headers=self._headers_auth(),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error("[MiCorreo] Error de red en GET /agencies: %s", exc)
            raise MiCorreoAPIError(f"Error de conexión al consultar sucursales: {exc}") from exc

        if response.status_code >= 400:
            logger.error(
                "[MiCorreo] Error HTTP %s en GET /agencies: %s",
                response.status_code,
                response.text,
            )
            raise MiCorreoAPIError(
                f"MiCorreo rechazó la consulta de sucursales (HTTP {response.status_code}).",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            agencias = response.json()
        except ValueError as exc:
            raise MiCorreoAPIError("Respuesta no JSON desde MiCorreo /agencies.") from exc

        if not isinstance(agencias, list):
            agencias = agencias.get("agencies", []) if isinstance(agencias, dict) else []

        activas_con_pickup = []
        for ag in agencias:
            if not isinstance(ag, dict):
                continue
            status = str(ag.get("status", "ACTIVE")).strip().upper()
            services = ag.get("services") or {}
            pickup_ok = services.get("pickupAvailability") is True
            if status == "ACTIVE" and pickup_ok:
                activas_con_pickup.append(ag)

        return activas_con_pickup

    # ------------------------------------------------------------------
    # 4. Importación de envío (POST /shipping/import)
    # ------------------------------------------------------------------
    @classmethod
    def calcular_dimensiones_pedido(cls, pedido) -> dict[str, int]:
        """
        Calcula el peso total (g) y las dimensiones consolidadas (cm) como enteros
        a partir de los ítems de un `Pedido`, respetando los topes de MiCorreo.
        """
        items_qs = list(pedido.items.select_related("producto").all())
        if not items_qs:
            return {"weight": 500, "height": 15, "width": 15, "length": 15}

        peso_total = 0
        alto_acum = 0
        ancho_max = 1
        largo_max = 1

        for item in items_qs:
            cant = max(1, int(item.cantidad or 1))
            prod = item.producto
            peso_unit = int(getattr(prod, "peso_gramos", 500) or 500)
            alto_unit = int(getattr(prod, "alto_cm", 15) or 15)
            ancho_unit = int(getattr(prod, "ancho_cm", 15) or 15)
            largo_unit = int(getattr(prod, "largo_cm", 15) or 15)

            peso_total += peso_unit * cant
            alto_acum += alto_unit * cant
            ancho_max = max(ancho_max, ancho_unit)
            largo_max = max(largo_max, largo_unit)

        if peso_total < PESO_MIN_GRAMOS or peso_total > PESO_MAX_GRAMOS:
            raise MiCorreoValidationError(
                f"El peso total del pedido ({peso_total} g) está fuera del rango permitido ({PESO_MIN_GRAMOS}..{PESO_MAX_GRAMOS} g)."
            )

        # Si el apilado simple supera 300 cm de suma de lados pero cada ítem es válido,
        # ajustamos el alto consolidado al tope máximo permitido de caja única (300 - ancho - largo).
        max_alto_permitido = SUMA_LADOS_MAX_CM - ancho_max - largo_max
        if max_alto_permitido < 1:
            raise MiCorreoValidationError(
                f"Las dimensiones del pedido superan el límite máximo de {SUMA_LADOS_MAX_CM} cm de suma de lados."
            )
        alto_final = min(alto_acum, max_alto_permitido)

        return {
            "weight": int(peso_total),
            "height": int(max(1, alto_final)),
            "width": int(max(1, ancho_max)),
            "length": int(max(1, largo_max)),
        }

    def importar_envio(self, pedido) -> dict[str, Any]:
        """
        Importa un pedido pago a MiCorreo mediante `POST /shipping/import`.
        Envía `customerId`, `extOrderId`, `orderNumber`, `recipient` y `shipping`
        con `productType: "CP"`, `deliveryType`, `agency` (si es 'S'), `declaredValue`
        y medidas/peso enteros.
        Bloquea pedidos no pagados y pedidos ya importados (idempotencia anti-duplicados).
        """
        if getattr(pedido, "envio_importado_micorreo", False) or getattr(pedido, "tracking_number", None):
            raise MiCorreoValidationError(
                f"El pedido #{getattr(pedido, 'id', '')} ya fue importado previamente a MiCorreo."
            )

        estado_pedido = str(getattr(pedido, "estado", "") or "").strip().lower()
        if estado_pedido and estado_pedido not in ("pagado", "entregado"):
            raise MiCorreoValidationError(
                f"No se puede importar el pedido #{getattr(pedido, 'id', '')} porque su estado es '{estado_pedido}' (debe estar Pagado)."
            )

        tipo_entrega = (
            str(getattr(pedido, "tipo_entrega", "") or getattr(pedido, "envio_modalidad", "") or "D")
            .strip()
            .upper()
        )
        if tipo_entrega not in ("D", "S"):
            raise MiCorreoValidationError(
                f"El tipo de entrega '{tipo_entrega}' no es válido para MiCorreo (debe ser 'D' o 'S')."
            )

        agency_code = (getattr(pedido, "sucursal_codigo", None) or "").strip() or None
        if tipo_entrega == "S" and not agency_code:
            raise MiCorreoValidationError(
                "Para envíos con retiro en sucursal ('S') es obligatorio indicar 'sucursal_codigo' (agency)."
            )

        cp_limpio = limpiar_codigo_postal(getattr(pedido, "codigo_postal", ""))
        prov_code = (getattr(pedido, "provincia_codigo", None) or "").strip().upper()
        if not prov_code or prov_code not in PROVINCIAS_MICORREO:
            prov_code = inferir_provincia_por_cp(getattr(pedido, "codigo_postal", ""))

        if tipo_entrega == "D":
            if not getattr(pedido, "calle", "").strip() or not getattr(pedido, "numero", "").strip():
                raise MiCorreoValidationError(
                    "Calle y número son obligatorios para importar un envío a domicilio ('D')."
                )
            if not cp_limpio:
                raise MiCorreoValidationError(
                    "El código postal es obligatorio para importar un envío a domicilio ('D')."
                )

        dims = self.calcular_dimensiones_pedido(pedido)
        subtotal_dec = getattr(pedido, "subtotal", None) or Decimal("0")
        total_dec = getattr(pedido, "total", None) or Decimal("0")
        valor_declarado = float(subtotal_dec if subtotal_dec > 0 else total_dec)

        piso_str, depto_str = _separar_piso_depto(getattr(pedido, "piso_depto", ""))
        order_ref = str(pedido.id or pedido.codigo)
        telefono_limpio = re.sub(r"[^\d]", "", str(getattr(pedido, "telefono", "") or ""))

        address_payload = None
        if tipo_entrega == "D":
            address_payload = {
                "streetName": str(pedido.calle).strip(),
                "streetNumber": str(pedido.numero).strip(),
                "floor": piso_str,
                "apartment": depto_str,
                "city": str(getattr(pedido, "localidad", "") or "").strip(),
                "provinceCode": prov_code,
                "postalCode": cp_limpio,
            }

        shipping_payload: dict[str, Any] = {
            "deliveryType": tipo_entrega,
            "productType": "CP",
            "agency": agency_code if tipo_entrega == "S" else None,
            "declaredValue": valor_declarado,
            "weight": int(dims["weight"]),
            "height": int(dims["height"]),
            "length": int(dims["length"]),
            "width": int(dims["width"]),
        }
        if address_payload is not None:
            shipping_payload["address"] = address_payload

        payload = {
            "customerId": self.customer_id,
            "extOrderId": order_ref,
            "orderNumber": order_ref,
            "sender": {
                "name": None,
                "phone": None,
                "cellPhone": None,
                "email": None,
                "originAddress": {
                    "streetName": None,
                    "streetNumber": None,
                    "floor": None,
                    "apartment": None,
                    "city": None,
                    "provinceCode": None,
                    "postalCode": None,
                },
            },
            "recipient": {
                "name": pedido.nombre_completo or pedido.nombre,
                "phone": telefono_limpio,
                "cellPhone": telefono_limpio,
                "email": pedido.email,
            },
            "shipping": shipping_payload,
        }

        url = f"{self.base_url}/shipping/import"
        headers = self._headers_auth()

        try:
            response = requests.post(url, json=payload, headers=headers, timeout=self.timeout)
        except requests.RequestException as exc:
            logger.error("[MiCorreo] Error de red en POST /shipping/import: %s", exc)
            raise MiCorreoAPIError(f"Error de conexión al importar envío en MiCorreo: {exc}") from exc

        if response.status_code >= 400:
            logger.error(
                "[MiCorreo] Error HTTP %s en POST /shipping/import: %s",
                response.status_code,
                response.text,
            )
            raise MiCorreoAPIError(
                f"MiCorreo rechazó la importación del envío (HTTP {response.status_code}): {response.text}",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            data = response.json() if response.text else {}
        except ValueError:
            data = {}

        return data

    # ------------------------------------------------------------------
    # 5. Seguimiento (GET /shipping/tracking)
    # ------------------------------------------------------------------
    def consultar_tracking(self, shipping_id: str) -> list[dict[str, Any]] | dict[str, Any]:
        """
        Consulta el historial de eventos de un envío en `GET /shipping/tracking` por `shippingId`.
        """
        sid = str(shipping_id or "").strip()
        if not sid:
            raise MiCorreoValidationError("El parámetro 'shippingId' es obligatorio para consultar el seguimiento.")

        url = f"{self.base_url}/shipping/tracking"
        headers = self._headers_auth()
        payload = {"shippingId": sid}

        try:
            response = requests.get(
                url,
                params=payload,
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error("[MiCorreo] Error de red en GET /shipping/tracking: %s", exc)
            raise MiCorreoAPIError(f"Error de conexión al consultar tracking en MiCorreo: {exc}") from exc

        if response.status_code >= 400:
            logger.error(
                "[MiCorreo] Error HTTP %s en GET /shipping/tracking: %s",
                response.status_code,
                response.text,
            )
            raise MiCorreoAPIError(
                f"MiCorreo rechazó la consulta de seguimiento (HTTP {response.status_code}).",
                status_code=response.status_code,
                payload=response.text,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise MiCorreoAPIError("Respuesta no JSON desde MiCorreo /shipping/tracking.") from exc

    # Alias semántico
    obtener_seguimiento = consultar_tracking


def importar_envio_micorreo_seguro(
    pedido_id: int,
    *,
    solo_si_credenciales: bool = False,
) -> tuple[bool, str]:
    """
    Importa de forma segura, idempotente y tolerante a fallos un pedido pago
    a la API de MiCorreo (`POST /shipping/import`).

    Condiciones de seguridad:
    - Solo importa pedidos con `metodo_envio == correo_argentino` y `tipo_entrega` en ('D', 'S').
      Ignora pedidos de Retiro en local.
    - Bloquea pedidos no pagados o con alertas de fraude/contracargo de Mercado Pago.
    - Idempotente: si ya tiene `envio_importado_micorreo=True` o `tracking_number`, omite la llamada.
    - Tolerante a fallos: jamás lanza excepciones; guarda el error con fecha/hora en `pedido.notas`
      y deja `envio_importado_micorreo=False` para permitir reintentos.
    """
    from pedidos.models import Pago, Pedido

    pedido = (
        Pedido.objects.prefetch_related("items__producto", "pagos")
        .filter(pk=pedido_id)
        .first()
    )
    if pedido is None:
        return False, f"Pedido #{pedido_id} no encontrado."

    if pedido.tiene_bloqueo_envio_mp:
        return (
            False,
            f"Pedido #{pedido.id}: IMPORTACIÓN BLOQUEADA — el pedido registra una alerta activa de "
            f"'{pedido.get_alerta_mp_display()}' en Mercado Pago.",
        )

    if pedido.envio_importado_micorreo or pedido.tracking_number:
        return (
            False,
            f"Pedido #{pedido.id}: ya fue importado previamente a MiCorreo (bloqueado para evitar duplicados).",
        )

    if (
        pedido.metodo_envio != Pedido.MetodoEnvio.CORREO_ARGENTINO
        or (pedido.envio_modalidad or "").strip().upper() in ("LOCAL", "L")
        or (pedido.tipo_entrega or "").strip().upper() not in ("D", "S")
    ):
        return (
            False,
            f"Pedido #{pedido.id}: omitido porque su modalidad no requiere envío por Correo Argentino (Retiro en local).",
        )

    tiene_pago_aprobado = (
        pedido.estado in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO)
        or pedido.pagos.filter(estado_mp=Pago.EstadoMP.APPROVED).exists()
    )
    if not tiene_pago_aprobado:
        return (
            False,
            f"Pedido #{pedido.id}: omitido porque aún no figura como Pagado (estado: {pedido.get_estado_display()}).",
        )

    servicio = MiCorreoService()
    if solo_si_credenciales and not servicio.tiene_credenciales:
        logger.info(
            "[MiCorreo Auto] Pedido #%s omitido: credenciales MICORREO_USER/PASSWORD no configuradas.",
            pedido.id,
        )
        return False, "Credenciales de MiCorreo no configuradas."

    ahora_str = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M")
    try:
        respuesta = servicio.importar_envio(pedido)
        tracking = (
            respuesta.get("trackingNumber")
            or respuesta.get("shippingId")
            or pedido.tracking_number
        )
        nota_ok = f"[MiCorreo OK {ahora_str}] Envío importado correctamente" + (
            f" (Tracking: {tracking})" if tracking else ""
        )
        nuevas_notas = f"{pedido.notas}\n{nota_ok}".strip() if pedido.notas else nota_ok
        update_kwargs = {
            "envio_importado_micorreo": True,
            "notas": nuevas_notas,
            "actualizado": timezone.now(),
        }
        if tracking:
            update_kwargs["tracking_number"] = str(tracking)
            update_kwargs["codigo_seguimiento"] = str(tracking)
        # Usar .update() para no disparar post_save recursivamente
        Pedido.objects.filter(pk=pedido.pk).update(**update_kwargs)
        return True, f"Pedido #{pedido.id}: importado a MiCorreo" + (f" (Tracking: {tracking})." if tracking else ".")
    except Exception as exc:
        logger.error("[MiCorreo Auto] Error al importar Pedido #%s: %s", pedido.id, exc)
        detalle_err = (
            f"[Error MiCorreo {ahora_str}] {exc} "
            "(podés corregir los datos y reintentar la importación desde el panel)"
        )
        nuevas_notas = f"{pedido.notas}\n{detalle_err}".strip() if pedido.notas else detalle_err
        # Usar .update() para persistir el error sin disparar post_save en bucle
        Pedido.objects.filter(pk=pedido.pk).update(
            notas=nuevas_notas,
            envio_importado_micorreo=False,
            actualizado=timezone.now(),
        )
        return False, f"Pedido #{pedido.id}: error al importar a MiCorreo — {exc}"
