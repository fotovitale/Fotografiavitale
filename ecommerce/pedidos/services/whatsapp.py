"""
Servicio de notificaciones automáticas por WhatsApp para Fotografía Vitale.

Implementa el doble envío de notificaciones tras confirmar una compra utilizando
plantillas de la API de Meta (WhatsApp Cloud API):
1. `enviar_aviso_compra_cliente(pedido)`: Envía la plantilla `aviso_compra_cliente`
   al número del cliente (`pedido.telefono`) con 3 parámetros:
   nombre del cliente, ID del pedido y monto total.
2. `enviar_alerta_local(pedido)`: Envía la plantilla `alerta_nuevo_pedido`
   al número comercial (`settings.WHATSAPP_BUSINESS_NUMBER`) con 5 parámetros:
   ID del pedido, nombre del cliente, monto total, detalle de ítems y código de seguimiento.
"""
import logging
import threading
from decimal import Decimal
from typing import List, Optional

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def _formatear_pesos(monto) -> str:
    """Formatea un número decimal como moneda argentina ($ 1.234,56)."""
    if monto is None:
        return "$0,00"
    try:
        val = float(monto)
        s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"${s}"
    except (ValueError, TypeError):
        return f"${monto}"


def _limpiar_numero(numero: Optional[str]) -> str:
    """Limpia el número telefónico dejando únicamente dígitos (sin + ni guiones)."""
    if not numero:
        return ""
    return "".join(c for c in str(numero) if c.isdigit())


def _obtener_endpoint_y_token():
    """Resuelve la URL del endpoint de Meta Cloud API y el token de acceso."""
    api_url = getattr(settings, "WHATSAPP_API_URL", "").strip()
    token = getattr(settings, "WHATSAPP_TOKEN", "").strip()
    phone_number_id = getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "").strip()

    if phone_number_id and not api_url:
        api_url = f"https://graph.facebook.com/v20.0/{phone_number_id}/messages"

    return api_url, token, phone_number_id


def _formatear_items_pedido(pedido) -> str:
    """
    Construye un string formateado con los ítems del pedido
    (ej: '1x Rifle Fox M60\\n2x Balines').
    """
    lineas = []
    items = (
        list(pedido.items.select_related("producto").all())
        if hasattr(pedido, "items")
        else getattr(pedido, "_items_cache", [])
    )
    if items:
        for it in items:
            nombre = getattr(it, "nombre_producto", "") or (
                it.producto.nombre if getattr(it, "producto", None) else "Producto"
            )
            lineas.append(f"{it.cantidad}x {nombre}")
    else:
        lineas.append("Sin detalle de ítems")
    return "\n".join(lineas)


def _enviar_plantilla_meta(
    destinatario: str,
    nombre_plantilla: str,
    parametros_texto: List[str],
    codigo_idioma: str = "es_AR",
) -> bool:
    """
    Envía un mensaje de plantilla (template) a través de la API de Meta (WhatsApp Cloud API).
    Mapea la lista `parametros_texto` dentro de `components[0].parameters` con `type: 'text'`.
    """
    numero_destino = _limpiar_numero(destinatario)
    if not numero_destino:
        logger.warning(
            "[WhatsApp Meta API] No se pudo enviar la plantilla '%s': número de destino vacío.",
            nombre_plantilla,
        )
        return False

    api_url, token, _ = _obtener_endpoint_y_token()

    parameters = [{"type": "text", "text": str(valor)} for valor in parametros_texto]

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": numero_destino,
        "type": "template",
        "template": {
            "name": nombre_plantilla,
            "language": {"code": codigo_idioma},
            "components": [
                {
                    "type": "body",
                    "parameters": parameters,
                }
            ],
        },
    }

    if not api_url or not token:
        logger.info(
            "[WhatsApp Mock] Credenciales no configuradas. Simulando envío de plantilla '%s' a %s con parámetros: %s",
            nombre_plantilla,
            numero_destino,
            parametros_texto,
        )
        return True

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(api_url, json=payload, headers=headers, timeout=12)
        if resp.status_code in (200, 201, 202):
            logger.info(
                "[WhatsApp Meta API] Plantilla '%s' enviada exitosamente a %s (HTTP %s).",
                nombre_plantilla,
                numero_destino,
                resp.status_code,
            )
            return True

        logger.error(
            "[WhatsApp Meta API] Error HTTP %s al enviar plantilla '%s' a %s: %s",
            resp.status_code,
            nombre_plantilla,
            numero_destino,
            resp.text,
        )
        return False
    except requests.RequestException as exc:
        logger.error(
            "[WhatsApp Meta API] Excepción de red enviando plantilla '%s' a %s: %s",
            nombre_plantilla,
            numero_destino,
            exc,
        )
        return False
    except Exception as exc:
        logger.error(
            "[WhatsApp Meta API] Error inesperado enviando plantilla '%s' a %s: %s",
            nombre_plantilla,
            numero_destino,
            exc,
        )
        return False


def enviar_aviso_compra_cliente(pedido) -> bool:
    """
    Envía la plantilla `aviso_compra_cliente` al número registrado en `pedido.telefono`.
    Mapea 3 variables ('parameters' tipo 'text'):
    1. Nombre del cliente
    2. ID del pedido
    3. Monto total
    """
    if not pedido:
        logger.warning("[WhatsApp Cliente] Pedido nulo al intentar enviar aviso_compra_cliente.")
        return False

    telefono_cliente = getattr(pedido, "telefono", "")
    if not _limpiar_numero(telefono_cliente):
        logger.warning(
            "[WhatsApp Cliente] El Pedido #%s no tiene un teléfono válido registrado.",
            getattr(pedido, "id", "S/N"),
        )
        return False

    nombre_cliente = (
        getattr(pedido, "nombre_completo", "")
        or getattr(pedido, "nombre", "")
        or "Cliente"
    ).strip()
    pedido_id = str(getattr(pedido, "id", None) or getattr(pedido, "codigo", "S/N"))
    monto_total = _formatear_pesos(getattr(pedido, "total", Decimal("0")))

    parametros = [
        nombre_cliente,
        pedido_id,
        monto_total,
    ]

    exito = _enviar_plantilla_meta(
        destinatario=telefono_cliente,
        nombre_plantilla="aviso_compra_cliente",
        parametros_texto=parametros,
    )
    if exito:
        logger.info(
            "[WhatsApp Cliente] Confirmación 'aviso_compra_cliente' enviada con éxito para Pedido #%s.",
            pedido_id,
        )
    else:
        logger.error(
            "[WhatsApp Cliente] Falló el envío de 'aviso_compra_cliente' para Pedido #%s.",
            pedido_id,
        )
    return exito


def enviar_alerta_local(pedido, items_formateados: Optional[str] = None) -> bool:
    """
    Envía la plantilla `alerta_nuevo_pedido` al número definido en `settings.WHATSAPP_BUSINESS_NUMBER`.
    Mapea 5 variables ('parameters' tipo 'text'):
    1. ID del pedido
    2. Nombre del cliente
    3. Monto total
    4. String formateado con los items del pedido (ej: '1x Rifle Fox M60\\n2x Balines')
    5. `pedido.codigo_seguimiento` (si es null/vacío, envía 'Pendiente')
    """
    if not pedido:
        logger.warning("[WhatsApp Local] Pedido nulo al intentar enviar alerta_nuevo_pedido.")
        return False

    numero_negocio = getattr(settings, "WHATSAPP_BUSINESS_NUMBER", "5492634779824")
    pedido_id = str(getattr(pedido, "id", None) or getattr(pedido, "codigo", "S/N"))
    nombre_cliente = (
        getattr(pedido, "nombre_completo", "")
        or getattr(pedido, "nombre", "")
        or "Cliente"
    ).strip()
    monto_total = _formatear_pesos(getattr(pedido, "total", Decimal("0")))
    detalle_items = items_formateados or _formatear_items_pedido(pedido)
    codigo_seguimiento = getattr(pedido, "codigo_seguimiento", None) or "Pendiente"

    parametros = [
        pedido_id,
        nombre_cliente,
        monto_total,
        detalle_items,
        str(codigo_seguimiento),
    ]

    exito = _enviar_plantilla_meta(
        destinatario=numero_negocio,
        nombre_plantilla="alerta_nuevo_pedido",
        parametros_texto=parametros,
    )
    if exito:
        logger.info(
            "[WhatsApp Local] Alerta 'alerta_nuevo_pedido' enviada con éxito al local para Pedido #%s.",
            pedido_id,
        )
    else:
        logger.error(
            "[WhatsApp Local] Falló el envío de 'alerta_nuevo_pedido' al local para Pedido #%s.",
            pedido_id,
        )
    return exito


def formatear_alerta_venta(pedido, pago=None, payment_id: Optional[str] = None) -> str:
    """
    Construye una representación legible del resumen de venta del pedido.
    """
    codigo_corto = str(getattr(pedido, "codigo", ""))[:8].upper()
    pedido_id = getattr(pedido, "id", None) or "S/N"
    fecha_dt = getattr(pedido, "creado", None) or timezone.now()
    fecha_str = fecha_dt.strftime("%d/%m/%Y %H:%M")

    nombre_cliente = getattr(pedido, "nombre_completo", "") or getattr(pedido, "nombre", "Cliente")
    telefono_cliente = getattr(pedido, "telefono", "") or "No especificado"
    email_cliente = getattr(pedido, "email", "") or "No especificado"

    detalle_items = _formatear_items_pedido(pedido)
    subtotal_str = _formatear_pesos(getattr(pedido, "subtotal", Decimal("0")))
    total_str = _formatear_pesos(getattr(pedido, "total", Decimal("0")))
    id_transaccion = payment_id or (getattr(pago, "mp_payment_id", "") if pago else "") or "N/A"
    codigo_seguimiento = getattr(pedido, "codigo_seguimiento", None) or "Pendiente"

    necesita_fotos = getattr(pedido, "necesita_fotos", False) or getattr(pedido, "requiere_fotos", False)
    aviso_fotos = "\n📸 ATENCIÓN - FOTOS REQUERIDAS" if necesita_fotos else ""

    return (
        f"Pedido #{pedido_id} ({codigo_corto}) - {fecha_str}\n"
        f"Cliente: {nombre_cliente} | Tel: {telefono_cliente} | Email: {email_cliente}\n"
        f"Productos:\n{detalle_items}\n"
        f"Subtotal: {subtotal_str} | Total: {total_str}\n"
        f"Pago: APROBADO ({id_transaccion}) | Seguimiento: {codigo_seguimiento}"
        f"{aviso_fotos}"
    ).strip()


def _ejecutar_doble_envio(pedido, items_formateados: Optional[str] = None) -> bool:
    """
    Ejecuta secuencialmente el envío de la notificación al cliente y la alerta al local,
    registrando el éxito o error de cada operación en los logs.
    """
    pedido_id = getattr(pedido, "id", "S/N")
    logger.info(
        "[WhatsApp Doble Envío] Iniciando envío secuencial de notificaciones para Pedido #%s.",
        pedido_id,
    )

    ok_cliente = enviar_aviso_compra_cliente(pedido)
    ok_local = enviar_alerta_local(pedido, items_formateados=items_formateados)

    if ok_cliente and ok_local:
        logger.info(
            "[WhatsApp Doble Envío] Ambas notificaciones (cliente y local) fueron enviadas con éxito para Pedido #%s.",
            pedido_id,
        )
    else:
        logger.warning(
            "[WhatsApp Doble Envío] Resultado parcial/fallido para Pedido #%s -> cliente=%s, local=%s.",
            pedido_id,
            ok_cliente,
            ok_local,
        )

    return bool(ok_cliente or ok_local)


def enviar_alerta_venta_whatsapp(
    pedido,
    pago=None,
    payment_id: Optional[str] = None,
    async_call: bool = True,
    force: bool = False,
    destinatario: Optional[str] = None,
):
    """
    Punto de entrada principal disparado al confirmar la venta en Mercado Pago.

    Ejecuta secuencialmente `enviar_aviso_compra_cliente(pedido)` y `enviar_alerta_local(pedido)`
    dentro de un hilo (`threading.Thread`) cuando `async_call=True` (o sincrónicamente si `async_call=False`),
    garantizando idempotencia mediante `pedido.alerta_whatsapp_enviada`.
    """
    if not pedido:
        logger.warning("[WhatsApp Doble Envío] Se intentó enviar alerta con pedido nulo.")
        return False

    if not force and getattr(pedido, "alerta_whatsapp_enviada", False):
        logger.info(
            "[WhatsApp Doble Envío] Pedido #%s ya tiene alerta enviada. Se omite reenvío.",
            getattr(pedido, "id", "S/N"),
        )
        return False

    try:
        # Pre-calcular el string de ítems en el hilo principal para evitar consultas ORM perezosas entre hilos
        items_str = _formatear_items_pedido(pedido)

        if hasattr(pedido, "alerta_whatsapp_enviada") and not pedido.alerta_whatsapp_enviada:
            pedido.alerta_whatsapp_enviada = True
            if getattr(pedido, "pk", None):
                pedido.save(update_fields=["alerta_whatsapp_enviada", "actualizado"])

        if async_call:
            hilo = threading.Thread(
                target=_ejecutar_doble_envio,
                args=(pedido, items_str),
                daemon=True,
                name=f"WhatsAppAlert-Pedido-{getattr(pedido, 'id', 'new')}",
            )
            hilo.start()
            return hilo
        else:
            return _ejecutar_doble_envio(pedido, items_formateados=items_str)

    except Exception as exc:
        logger.error(
            "[WhatsApp Doble Envío] Error procesando notificaciones para Pedido #%s: %s",
            getattr(pedido, "id", "S/N"),
            exc,
            exc_info=True,
        )
        return False
