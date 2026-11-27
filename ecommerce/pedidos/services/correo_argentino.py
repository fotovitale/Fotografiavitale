"""
Servicio de integración logística con Correo Argentino (MiCorreo / Paq.ar API).

Opera en modo simulación (Mock) cuando las credenciales no están configuradas,
devolviendo respuestas exitosas simuladas para no bloquear el flujo de checkout,
pero manteniendo toda la estructura de peticiones HTTP con `requests`.
"""
import logging
import os
from decimal import Decimal
import requests
from django.conf import settings

logger = logging.getLogger(__name__)

# Endpoints base según entorno (Sandbox vs Producción)
URLS_BASE = {
    "sandbox": "https://apitest.correoargentino.com.ar/micorreo/v1",
    "production": "https://api.correoargentino.com.ar/micorreo/v1",
    "produccion": "https://api.correoargentino.com.ar/micorreo/v1",
}


def _obtener_configuracion():
    """Obtiene las variables de configuración de Correo Argentino desde settings o entorno."""
    entorno = (
        getattr(settings, "CORREO_ARG_ENTORNO", None)
        or os.getenv("CORREO_ARG_ENTORNO", "sandbox")
    ).strip().lower()
    usuario = (
        getattr(settings, "CORREO_ARG_USUARIO", None)
        or os.getenv("CORREO_ARG_USUARIO", "")
    ).strip()
    contrasena = (
        getattr(settings, "CORREO_ARG_CONTRASEÑA", None)
        or os.getenv("CORREO_ARG_CONTRASEÑA", "")
    ).strip()
    base_url = URLS_BASE.get(entorno, URLS_BASE["sandbox"])
    return {
        "entorno": entorno,
        "usuario": usuario,
        "contrasena": contrasena,
        "base_url": base_url,
        "tiene_credenciales": bool(usuario and contrasena),
    }


def _obtener_token_autenticacion():
    """
    Solicita un token JWT a la API de Correo Argentino mediante Basic Auth.
    Si no hay credenciales configuradas, retorna None para activar el modo Mock.
    """
    config = _obtener_configuracion()
    if not config["tiene_credenciales"]:
        return None

    url = f"{config['base_url']}/token"
    try:
        response = requests.post(
            url,
            auth=(config["usuario"], config["contrasena"]),
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("token")
    except requests.RequestException as exc:
        logger.warning(
            "[Correo Argentino] Error al autenticar con API (%s). Usando modo simulación: %s",
            url,
            exc,
        )
        return None


def cotizar_envio(cp_destino, peso, volumen):
    """
    Cotiza el costo de envío hacia `cp_destino` según `peso` (kg) y `volumen` (cm3 o m3).

    Estructura la petición HTTP con `requests` hacia el endpoint `/rates`.
    En ausencia de credenciales (o en modo simulación), retorna una respuesta
    hardcodeada simulando un caso de éxito con costo fijo de $5000.
    """
    config = _obtener_configuracion()
    url = f"{config['base_url']}/rates"

    payload = {
        "postalCodeOrigin": "5570",  # San Martín, Mendoza
        "postalCodeDestination": str(cp_destino).strip(),
        "deliveredType": "D",
        "dimensions": {
            "weight": float(peso or 1.0),
            "volume": float(volumen or 1000.0),
        },
    }

    token = _obtener_token_autenticacion()
    if token:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=10)
            response.raise_for_status()
            data = response.json()
            return {
                "exito": True,
                "modo": config["entorno"],
                "cp_destino": str(cp_destino),
                "costo": Decimal(str(data.get("price", 5000))),
                "moneda": "ARS",
                "servicio": data.get("productName", "Correo Argentino Clásico"),
                "demora_estimada": data.get("deliveryTime", "3 a 6 días hábiles"),
                "raw": data,
            }
        except requests.RequestException as exc:
            logger.error("[Correo Argentino] Error al cotizar envío en API: %s", exc)

    # Respuesta hardcodeada simulando caso de éxito (Mock)
    logger.info(
        "[Correo Argentino Mock] Simulando cotización exitosa para CP %s (peso=%s, volumen=%s)",
        cp_destino,
        peso,
        volumen,
    )
    return {
        "exito": True,
        "modo": "mock",
        "cp_destino": str(cp_destino),
        "costo": Decimal("5000.00"),
        "valor": 5000.0,
        "moneda": "ARS",
        "servicio": "Correo Argentino - Envío Estándar",
        "demora_estimada": "3 a 5 días hábiles",
    }


def generar_etiqueta(pedido):
    """
    Solicita la generación del envío y su etiqueta logística para una instancia de `Pedido`.

    Estructura la petición HTTP POST con `requests` hacia `/shipping/import`.
    En modo simulación (sin credenciales), devuelve un código de seguimiento y una
    URL de etiqueta simulada, y actualiza los campos del pedido si corresponde.
    """
    config = _obtener_configuracion()
    url = f"{config['base_url']}/shipping/import"

    referencia = str(getattr(pedido, "id", None) or getattr(pedido, "codigo", "0001"))
    payload = {
        "extOrderId": referencia,
        "orderNumber": referencia,
        "sender": {
            "businessName": "Fotografía Vitale",
        },
        "recipient": {
            "name": getattr(pedido, "nombre_completo", "") or getattr(pedido, "nombre", ""),
            "email": getattr(pedido, "email", ""),
            "phone": getattr(pedido, "telefono", ""),
        },
        "shipping": {
            "deliveryType": "D",
            "address": {
                "streetName": getattr(pedido, "calle", ""),
                "streetNumber": getattr(pedido, "numero", ""),
                "floor": getattr(pedido, "piso_depto", ""),
                "city": getattr(pedido, "localidad", ""),
                "postalCode": getattr(pedido, "codigo_postal", ""),
            },
        },
    }

    token = _obtener_token_autenticacion()
    if token:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=12)
            response.raise_for_status()
            data = response.json()
            tracking = data.get("trackingNumber") or f"CA{referencia.zfill(9)}AR"
            etiqueta_url = (
                data.get("labelUrl")
                or f"https://api.correoargentino.com.ar/labels/{tracking}.pdf"
            )
            if hasattr(pedido, "codigo_seguimiento"):
                pedido.codigo_seguimiento = tracking
                pedido.etiqueta_envio = etiqueta_url
                if getattr(pedido, "pk", None):
                    pedido.save(update_fields=["codigo_seguimiento", "etiqueta_envio", "actualizado"])
            return {
                "exito": True,
                "modo": config["entorno"],
                "codigo_seguimiento": tracking,
                "etiqueta_url": etiqueta_url,
                "raw": data,
            }
        except requests.RequestException as exc:
            logger.error("[Correo Argentino] Error al generar etiqueta en API: %s", exc)

    # Respuesta hardcodeada simulando caso de éxito (Mock)
    codigo_mock = f"CA{str(referencia).zfill(9)}AR"
    etiqueta_mock_url = f"https://sandbox.correoargentino.com.ar/etiquetas/mock-{codigo_mock}.pdf"

    logger.info(
        "[Correo Argentino Mock] Simulando generación de etiqueta para Pedido #%s -> %s",
        referencia,
        etiqueta_mock_url,
    )

    if hasattr(pedido, "codigo_seguimiento"):
        pedido.codigo_seguimiento = codigo_mock
        pedido.etiqueta_envio = etiqueta_mock_url
        if getattr(pedido, "pk", None):
            pedido.save(update_fields=["codigo_seguimiento", "etiqueta_envio", "actualizado"])

    return {
        "exito": True,
        "modo": "mock",
        "codigo_seguimiento": codigo_mock,
        "etiqueta_url": etiqueta_mock_url,
    }


def consultar_tracking(codigo):
    """
    Consulta el estado de seguimiento de un envío en Correo Argentino a partir de su `codigo`.

    Estructura la petición HTTP GET con `requests` hacia `/shipping/tracking`.
    En modo simulación (sin credenciales), devuelve estado 'En tránsito'.
    """
    config = _obtener_configuracion()
    url = f"{config['base_url']}/shipping/tracking"
    params = {"trackingNumber": str(codigo).strip()}

    token = _obtener_token_autenticacion()
    if token:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        try:
            response = requests.get(url, params=params, headers=headers, timeout=10)
            response.raise_for_status()
            data = response.json()
            return {
                "exito": True,
                "modo": config["entorno"],
                "codigo": str(codigo).strip(),
                "estado": data.get("status", "En tránsito"),
                "eventos": data.get("events", []),
                "raw": data,
            }
        except requests.RequestException as exc:
            logger.error("[Correo Argentino] Error al consultar tracking en API: %s", exc)

    # Respuesta hardcodeada simulando caso de éxito (Mock)
    logger.info("[Correo Argentino Mock] Simulando consulta de tracking para código %s", codigo)
    return {
        "exito": True,
        "modo": "mock",
        "codigo": str(codigo).strip(),
        "estado": "En tránsito",
        "descripcion": "El paquete se encuentra en viaje hacia la sucursal de destino.",
        "eventos": [
            {"estado": "Ingreso al circuito operativo", "planta": "CTP Mendoza"},
            {"estado": "En tránsito", "planta": "En distribución hacia destino"},
        ],
    }

