"""
Integración con Mercado Pago (Checkout Pro).
Genera preferencias de pago sumando productos y costos de envío.
"""
import hashlib
import hmac
import logging
import os
from decimal import Decimal

import mercadopago
import requests
from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

MP_API_BASE = "https://api.mercadopago.com"


def obtener_access_token():
    """Obtiene el Access Token de Mercado Pago desde settings o desde variables de entorno."""
    token = getattr(settings, "MERCADOPAGO_ACCESS_TOKEN", None)
    if token is None:
        token = os.environ.get("MERCADOPAGO_ACCESS_TOKEN", "")
    return str(token).strip()


def obtener_webhook_secret() -> str:
    """Obtiene la clave secreta de firma de Webhooks (MERCADOPAGO_WEBHOOK_SECRET)."""
    secret = getattr(settings, "MERCADOPAGO_WEBHOOK_SECRET", None)
    if secret is None:
        secret = os.environ.get("MERCADOPAGO_WEBHOOK_SECRET", "")
    return str(secret).strip()


def generar_firma_hmac_mp(
    secret: str,
    data_id: str = "",
    request_id: str = "",
    ts: str = "",
) -> str:
    """
    Construye el manifest oficial de Mercado Pago:
        id:[data.id_url_lowercase];request-id:[x-request-id_header];ts:[ts_header];
    (omitiendo pares opcionales vacíos y convirtiendo IDs alfanuméricos a minúsculas)
    y calcula su firma HMAC-SHA256 en hexadecimal.
    """
    partes = []
    data_id_clean = str(data_id or "").strip().lower()
    req_id_clean = str(request_id or "").strip()
    ts_clean = str(ts or "").strip()

    if data_id_clean:
        partes.append(f"id:{data_id_clean};")
    if req_id_clean:
        partes.append(f"request-id:{req_id_clean};")
    if ts_clean:
        partes.append(f"ts:{ts_clean};")

    manifest = "".join(partes)
    return hmac.new(
        secret.encode("utf-8"),
        manifest.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def validar_firma_webhook_mp(request, datos: dict | None = None) -> tuple[bool, str]:
    """
    Valida criptográficamente el header `x-signature` y `x-request-id` usando HMAC-SHA256
    con `MERCADOPAGO_WEBHOOK_SECRET`.
    Si `MERCADOPAGO_WEBHOOK_SECRET` no está configurada (vacía), omite la validación para no bloquear entornos sin firma.
    """
    secret = obtener_webhook_secret()
    if not secret:
        return True, "sin_secreto_configurado"

    x_signature = (
        request.headers.get("x-signature")
        or request.META.get("HTTP_X_SIGNATURE")
        or ""
    ).strip()
    x_request_id = (
        request.headers.get("x-request-id")
        or request.META.get("HTTP_X_REQUEST_ID")
        or ""
    ).strip()

    if not x_signature:
        logger.warning(
            "[SEGURIDAD MP] Webhook rechazado: falta header x-signature (x-request-id=%s, IP=%s).",
            x_request_id or "-",
            request.META.get("REMOTE_ADDR", "-"),
        )
        return False, "Falta header x-signature."

    ts_val = ""
    v1_val = ""
    for segmento in x_signature.split(","):
        if "=" in segmento:
            clave, valor = segmento.split("=", 1)
            clave = clave.strip().lower()
            valor = valor.strip()
            if clave == "ts":
                ts_val = valor
            elif clave == "v1":
                v1_val = valor

    if not ts_val or not v1_val:
        logger.warning(
            "[SEGURIDAD MP] Webhook rechazado: formato inválido en x-signature='%s'.",
            x_signature[:80],
        )
        return False, "Formato inválido en header x-signature."

    datos_dict = datos if isinstance(datos, dict) else {}
    body_data_id = (
        (datos_dict.get("data") or {}).get("id")
        if isinstance(datos_dict.get("data"), dict)
        else None
    ) or datos_dict.get("id")

    # Según documentación oficial MP, data.id de la URL tiene prioridad en el manifest
    query_data_id = request.GET.get("data.id") or request.GET.get("id")
    candidatos_id = []
    if query_data_id is not None and str(query_data_id).strip() != "":
        candidatos_id.append(str(query_data_id).strip())
    if body_data_id is not None and str(body_data_id).strip() not in candidatos_id:
        candidatos_id.append(str(body_data_id).strip())
    if not candidatos_id:
        candidatos_id.append("")

    v1_lower = v1_val.lower()
    for cid in candidatos_id:
        calculada = generar_firma_hmac_mp(
            secret=secret,
            data_id=cid,
            request_id=x_request_id,
            ts=ts_val,
        )
        if hmac.compare_digest(calculada, v1_lower):
            return True, "firma_valida"

    logger.warning(
        "[SEGURIDAD MP] Firma HMAC-SHA256 inválida en webhook de Mercado Pago "
        "(x-request-id=%s, data.id=%s, IP=%s).",
        x_request_id or "-",
        candidatos_id[0] or "-",
        request.META.get("REMOTE_ADDR", "-"),
    )
    return False, "Firma criptográfica x-signature inválida."


def credenciales_configuradas():
    """True si está cargado el Access Token de Mercado Pago en settings o en el .env."""
    return bool(obtener_access_token())


def crear_preferencia_mp(items, payer=None, external_reference=None, back_urls=None, notification_url=None):
    """
    Crea una preferencia de pago en Mercado Pago a partir de una lista de ítems.
    Devuelve un diccionario con id, init_point y sandbox_init_point, o None si falla o no hay credenciales.
    """
    access_token = obtener_access_token()
    if not access_token:
        print("\n" + "=" * 60)
        print("[MERCADO PAGO ERROR] MERCADOPAGO_ACCESS_TOKEN no está configurado en settings ni en .env.")
        print("=" * 60 + "\n")
        logger.warning("MERCADOPAGO_ACCESS_TOKEN no configurado en settings ni en .env.")
        return None

    try:
        sdk = mercadopago.SDK(access_token)
        preference_data = {
            "items": items,
            "statement_descriptor": "FOTOGRAFIA VITALE",
        }
        if payer:
            preference_data["payer"] = payer
        if external_reference:
            preference_data["external_reference"] = str(external_reference)

        if back_urls:
            # Respetar el protocolo original (http o https) sin forzar HTTPS en entorno local
            preference_data["back_urls"] = dict(back_urls)
            success_url = str(back_urls.get("success") or "")
            # Mercado Pago solo permite auto_return: 'approved' si la URL de éxito es HTTPS.
            # En desarrollo local sobre HTTP plano, se omite auto_return para evitar el error HTTP 400 del SDK.
            if success_url.startswith("https://"):
                preference_data["auto_return"] = "approved"
        else:
            preference_data["auto_return"] = "approved"
            preference_data["back_urls"] = {
                "success": "https://fotografiavitale.com/pago/exitoso/",
                "failure": "https://fotografiavitale.com/carrito/",
                "pending": "https://fotografiavitale.com/pago/exitoso/",
            }

        if notification_url:
            preference_data["notification_url"] = notification_url

        respuesta = sdk.preference().create(preference_data)
        status_code = respuesta.get("status")
        res_data = respuesta.get("response", {})

        if status_code not in (200, 201):
            print("\n" + "=" * 60)
            print(f"[MERCADO PAGO ERROR] Falló la creación de preferencia (HTTP {status_code}):")
            if isinstance(res_data, dict):
                print(f" - Error: {res_data.get('error')}")
                print(f" - Mensaje: {res_data.get('message')}")
                causas = res_data.get("causes") or res_data.get("cause")
                if causas:
                    print(f" - Causas: {causas}")
            print(f"Respuesta completa del SDK: {res_data}")
            print("=" * 60 + "\n")
            logger.error(f"Error Mercado Pago API ({status_code}): {res_data}")
            return None

        init_point = res_data.get("init_point")
        # En entornos de desarrollo/DEBUG se puede utilizar sandbox si está presente
        if getattr(settings, "DEBUG", False) and res_data.get("sandbox_init_point"):
            init_point = res_data.get("sandbox_init_point")

        print(f"[MERCADO PAGO] Preferencia creada con éxito. ID: {res_data.get('id')} | Init Point: {init_point}")

        return {
            "id": res_data.get("id"),
            "init_point": init_point or res_data.get("init_point"),
            "sandbox_init_point": res_data.get("sandbox_init_point"),
            "raw": res_data,
        }
    except Exception as e:
        print("\n" + "=" * 60)
        print(f"[MERCADO PAGO EXCEPCIÓN] Error inesperado al invocar SDK de Mercado Pago: {e}")
        import traceback
        traceback.print_exc()
        print("=" * 60 + "\n")
        logger.error(f"Error al crear preferencia en Mercado Pago: {e}", exc_info=True)
        return None


def crear_preferencia(pedido, request=None, costo_envio=0, envio_nombre=None):
    """
    Crea una preferencia de pago para `pedido` sumando el costo de envío (si existe)
    y devuelve la URL de pago (`init_point`). Guarda `pedido.mp_preference_id`.
    """
    back_urls = None
    if request:
        from django.urls import reverse
        try:
            success_base = request.build_absolute_uri(reverse("pago_exitoso"))
        except Exception:
            success_base = request.build_absolute_uri("/pago/exitoso/")
        sep = "&" if "?" in success_base else "?"
        success_url = f"{success_base}{sep}pedido_id={pedido.id}&external_reference={pedido.id}"
        try:
            cart_url = request.build_absolute_uri(reverse("carrito"))
        except Exception:
            cart_url = request.build_absolute_uri("/carrito/")
        back_urls = {
            "success": success_url,
            "failure": cart_url,
            "pending": success_url,
        }

    pref_data = pedido.to_mp_preference(
        back_urls=back_urls,
        request=request,
        external_reference=str(pedido.id)
    )

    if costo_envio and float(costo_envio) > 0:
        pref_data["items"].append({
            "id": "ENVIO",
            "title": f"Costo de Envío ({envio_nombre or 'Correo Argentino'})",
            "quantity": 1,
            "unit_price": float(costo_envio),
            "currency_id": getattr(settings, "MONEDA", "ARS"),
        })

    resultado = crear_preferencia_mp(
        items=pref_data["items"],
        payer=pref_data.get("payer"),
        external_reference=pref_data.get("external_reference"),
        back_urls=pref_data.get("back_urls"),
    )

    if resultado and resultado.get("id"):
        pedido.mp_preference_id = resultado["id"]
        pedido.save(update_fields=["mp_preference_id", "actualizado"])
        return resultado.get("init_point")
    return None


def consultar_pago_mp(payment_id):
    """
    Consulta un pago directamente en la API oficial de Mercado Pago usando el Access Token.
    Retorna el diccionario `response` oficial de Mercado Pago, o None si falla o no hay token.
    """
    access_token = obtener_access_token()
    if not access_token or not payment_id:
        return None
    try:
        sdk = mercadopago.SDK(access_token)
        payment_info = sdk.payment().get(str(payment_id).strip())
        if isinstance(payment_info, dict) and payment_info.get("status") in (200, 201):
            return payment_info.get("response", {})
        # Si el SDK devuelve response directamente sin status 200 (ej. en mocks)
        resp = payment_info.get("response") if isinstance(payment_info, dict) else None
        if isinstance(resp, dict) and resp.get("status"):
            return resp
        return None
    except Exception as e:
        logger.error("Error consultando pago %s en Mercado Pago: %s", payment_id, e)
        return None


def verificar_pago_antifraude(payment_id, pedido=None):
    """
    Validación Antifraude de Mercado Pago:
    1. Toma el `payment_id` recibido y consulta la API oficial de Mercado Pago (con el Access Token).
    2. Verifica que el estado oficial (`status`) sea estrictamente `'approved'`.
    3. Resuelve el `Pedido` asociado (si no se pasó por parámetro, usando `external_reference`)
       y valida que el monto pagado (`transaction_amount`) coincida exactamente con `pedido.total`
       en la base de datos.

    Retorna una tupla `(es_valido: bool, datos_pago: dict | None, pedido_resuelto: Pedido | None, motivo: str)`.
    """
    from decimal import Decimal
    from pedidos.models import Pedido

    if not payment_id:
        return False, None, pedido, "ID de pago vacío."

    datos_pago = consultar_pago_mp(payment_id)
    if not datos_pago or not isinstance(datos_pago, dict):
        return False, None, pedido, "No se pudo obtener el pago desde la API oficial de Mercado Pago."

    estado_oficial = str(datos_pago.get("status") or "").strip().lower()
    if estado_oficial != "approved":
        return (
            False,
            datos_pago,
            pedido,
            f"El estado oficial en Mercado Pago no es 'approved' (recibido: '{estado_oficial}').",
        )

    # Resolver el pedido si no fue provisto
    if pedido is None:
        ext_ref = str(datos_pago.get("external_reference") or "").strip()
        if ext_ref:
            if ext_ref.isdigit():
                pedido = Pedido.objects.filter(id=int(ext_ref)).first()
            if not pedido:
                try:
                    pedido = Pedido.objects.filter(codigo=ext_ref).first()
                except Exception:
                    pass

    if pedido is None:
        return False, datos_pago, None, "No se encontró el Pedido asociado al pago."

    monto_raw = datos_pago.get("transaction_amount")
    if monto_raw is None:
        return False, datos_pago, pedido, "La respuesta de Mercado Pago no incluye 'transaction_amount'."

    try:
        monto_pagado = Decimal(str(monto_raw)).quantize(Decimal("0.01"))
        total_pedido = Decimal(str(pedido.total)).quantize(Decimal("0.01"))
    except Exception:
        return False, datos_pago, pedido, "Error al convertir los montos para validación."

    if monto_pagado != total_pedido:
        logger.warning(
            "[ANTIFRAUDE MP] Discrepancia de monto en Pedido #%s (Pago %s): pagado=%s vs total_bd=%s",
            pedido.id,
            payment_id,
            monto_pagado,
            total_pedido,
        )
        return (
            False,
            datos_pago,
            pedido,
            f"El monto pagado ({monto_pagado}) no coincide con el total del pedido ({total_pedido}).",
        )

    return True, datos_pago, pedido, "OK"


def procesar_webhook(datos, pedido=None):
    """
    Procesa una notificación de webhook de Mercado Pago (`datos` = JSON recibido).
    No confía únicamente en el JSON entrante: extrae el ID de pago, consulta la API
    oficial de Mercado Pago para verificar que `status == 'approved'` y valida que
    `transaction_amount` coincida exactamente con el total del pedido en la base de datos.
    """
    if not isinstance(datos, dict):
        return None

    payment_id = (
        (datos.get("data") or {}).get("id")
        if isinstance(datos.get("data"), dict)
        else None
    ) or datos.get("id")

    if not payment_id:
        return None

    es_valido, datos_pago, pedido_obj, motivo = verificar_pago_antifraude(
        payment_id=payment_id,
        pedido=pedido,
    )
    if not es_valido:
        logger.warning(
            "[ANTIFRAUDE MP] Webhook rechazado para payment_id=%s: %s",
            payment_id,
            motivo,
        )
        return None

    return datos_pago


def _mp_api_get(path: str) -> dict | None:
    """Realiza un GET autenticado con Bearer Token contra la API REST oficial de Mercado Pago."""
    access_token = obtener_access_token()
    if not access_token:
        return None
    url = f"{MP_API_BASE}/{path.lstrip('/')}"
    try:
        resp = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
            timeout=12,
        )
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, dict) else None
        logger.warning("[Mercado Pago API] GET %s devolvió HTTP %s.", path, resp.status_code)
        return None
    except Exception as exc:
        logger.error("[Mercado Pago API] Error en GET %s: %s", path, exc)
        return None


def consultar_merchant_order_mp(merchant_order_id: str | int) -> dict | None:
    """Consulta una orden comercial en `GET /merchant_orders/{id}`."""
    oid = str(merchant_order_id or "").strip()
    if not oid:
        return None
    return _mp_api_get(f"merchant_orders/{oid}")


def consultar_chargeback_mp(chargeback_id: str | int) -> dict | None:
    """Consulta un contracargo en `GET /v1/chargebacks/{id}`."""
    cid = str(chargeback_id or "").strip()
    if not cid:
        return None
    return _mp_api_get(f"v1/chargebacks/{cid}")


def consultar_claim_mp(claim_id: str | int) -> dict | None:
    """Consulta un reclamo posventa en `GET /post-purchase/v1/claims/{id}`."""
    clid = str(claim_id or "").strip()
    if not clid:
        return None
    return _mp_api_get(f"post-purchase/v1/claims/{clid}")


def resolver_pedido_mp(
    external_reference: str | None = None,
    payment_id: str | int | None = None,
    preference_id: str | None = None,
):
    """
    Resuelve un `Pedido` a partir de `payment_id` (en BD local o consultando API MP),
    `external_reference` (ID numérico o UUID `codigo`) o `mp_preference_id`.
    """
    from pedidos.models import Pago, Pedido

    pid_str = str(payment_id or "").strip()
    if pid_str and pid_str.lower() not in ("null", "none", "undefined"):
        pago_local = Pago.objects.filter(mp_payment_id=pid_str).select_related("pedido").first()
        if pago_local and pago_local.pedido:
            return pago_local.pedido

    ext_str = str(external_reference or "").strip()
    if ext_str and ext_str.lower() not in ("null", "none", "undefined"):
        if ext_str.isdigit():
            encontrado = Pedido.objects.filter(id=int(ext_str)).first()
            if encontrado:
                return encontrado
        try:
            encontrado = Pedido.objects.filter(codigo=ext_str).first()
            if encontrado:
                return encontrado
        except Exception:
            pass

    pref_str = str(preference_id or "").strip()
    if pref_str and pref_str.lower() not in ("null", "none", "undefined"):
        encontrado = Pedido.objects.filter(mp_preference_id=pref_str).first()
        if encontrado:
            return encontrado

    if pid_str and pid_str.lower() not in ("null", "none", "undefined"):
        pago_api = consultar_pago_mp(pid_str)
        if isinstance(pago_api, dict) and pago_api.get("external_reference"):
            return resolver_pedido_mp(external_reference=str(pago_api["external_reference"]))

    return None


def confirmar_pago_mp_idempotente(pedido, payment_id: str, datos_pago: dict, evento_origen: str = "payment"):
    """
    Confirma un pago aprobado de Mercado Pago sobre `pedido` de forma atómica e idempotente:
    descuenta stock y envía alerta WhatsApp únicamente en la primera transición a `PAGADO`.
    """
    from catalogo.models import Producto
    from pedidos.models import Pago, Pedido

    monto_raw = datos_pago.get("transaction_amount") or datos_pago.get("total_paid_amount") or pedido.total
    monto_dec = Decimal(str(monto_raw)).quantize(Decimal("0.01"))

    with transaction.atomic():
        p_actualizado = Pedido.objects.select_for_update().get(pk=pedido.pk)
        transicion_nueva = p_actualizado.estado != Pedido.Estado.PAGADO

        campos_update = ["mp_ultima_notificacion", "actualizado"]
        p_actualizado.mp_ultima_notificacion = {
            "evento": evento_origen,
            "payment_id": str(payment_id),
            "status": str(datos_pago.get("status") or "approved"),
            "monto": str(monto_dec),
        }

        if transicion_nueva:
            for item in p_actualizado.items.select_related("producto"):
                if item.producto_id:
                    prod = Producto.objects.select_for_update().get(pk=item.producto_id)
                    prod.stock = max(0, prod.stock - item.cantidad)
                    prod.save(update_fields=["stock", "actualizado"])
            p_actualizado.estado = Pedido.Estado.PAGADO
            campos_update.append("estado")

        p_actualizado.save(update_fields=campos_update)

        pago_obj, _ = Pago.objects.update_or_create(
            mp_payment_id=str(payment_id),
            defaults={
                "pedido": p_actualizado,
                "estado_mp": Pago.EstadoMP.APPROVED,
                "estado_detalle": str(datos_pago.get("status_detail") or "approved"),
                "monto": monto_dec,
                "metodo_pago": str(datos_pago.get("payment_type_id") or "Mercado Pago"),
                "respuesta_cruda": datos_pago,
            },
        )

    if transicion_nueva:
        try:
            from pedidos.services.whatsapp import enviar_alerta_venta_whatsapp

            enviar_alerta_venta_whatsapp(
                pedido=p_actualizado,
                pago=pago_obj,
                payment_id=str(payment_id),
                async_call=True,
            )
        except Exception:
            pass

    return p_actualizado, pago_obj, transicion_nueva
