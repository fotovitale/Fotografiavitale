"""
Vistas y Webhook de GOcuotas (API Redirect V1).

Incluye:
- Confirmación atómica e idempotente de pagos aprobados (`confirmar_pago_gocuotas_idempotente`),
  evitando doble descuento de stock o notificaciones duplicadas.
- Webhook servidor-a-servidor (`POST /webhooks/gocuotas/`) con verificación directa contra
  la API oficial de GOcuotas (`consultar_orden` / `buscar_orden_por_referencia`) y validación de monto en centavos.
- Rutas de retorno `url_success` y `url_failure` con validación real del estado de la orden.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt

from catalogo.models import Producto
from services.gocuotas import (
    GoCuotasError,
    GoCuotasService,
    monto_a_centavos,
)
from .models import Pago, Pedido

logger = logging.getLogger(__name__)

NUMERO_WSP = "+5492634779824"


def _resolver_pedido(
    order_id: str | None = None,
    order_reference_id: str | None = None,
    pedido_id_param: str | None = None,
    session_pedido_id: Any = None,
) -> Pedido | None:
    """Busca el Pedido correspondiente a partir de referencias de GOcuotas o sesión."""
    oid = str(order_id or "").strip()
    if oid and oid.lower() not in ("null", "none", "undefined"):
        encontrado = Pedido.objects.filter(gocuotas_order_id=oid).first()
        if encontrado:
            return encontrado

    for candidato in (order_reference_id, pedido_id_param, session_pedido_id):
        ref = str(candidato or "").strip()
        if not ref or ref.lower() in ("null", "none", "undefined"):
            continue
        if ref.isdigit():
            encontrado = Pedido.objects.filter(id=int(ref)).first()
            if encontrado:
                return encontrado
        try:
            encontrado = Pedido.objects.filter(codigo=ref).first()
            if encontrado:
                return encontrado
        except Exception:
            continue

    return None


def confirmar_pago_gocuotas_idempotente(
    pedido: Pedido,
    orden_api: dict[str, Any],
    order_id_hint: str | int | None = None,
) -> tuple[Pedido, Pago, bool]:
    """
    Actualiza `pedido` a estado PAGADO de forma transaccional e idempotente:
    - Si el pedido estaba PENDIENTE: descuenta stock una única vez, pasa a PAGADO y envía alerta WhatsApp.
    - Si el pedido ya estaba PAGADO: no vuelve a descontar stock ni duplica notificaciones.
    """
    gc_id = str(orden_api.get("id") or order_id_hint or pedido.gocuotas_order_id or pedido.id).strip()
    cuotas = orden_api.get("number_of_installments")
    detalle_estado = f"approved ({cuotas} cuotas)" if cuotas else "approved"

    with transaction.atomic():
        p_actualizado = Pedido.objects.select_for_update().get(pk=pedido.pk)
        transicion_a_pagado = p_actualizado.estado != Pedido.Estado.PAGADO

        campos_pedido = ["actualizado"]
        if gc_id and p_actualizado.gocuotas_order_id != gc_id:
            p_actualizado.gocuotas_order_id = gc_id
            campos_pedido.append("gocuotas_order_id")

        if p_actualizado.metodo_pago != Pedido.MetodoPago.GOCUOTAS:
            p_actualizado.metodo_pago = Pedido.MetodoPago.GOCUOTAS
            campos_pedido.append("metodo_pago")

        if transicion_a_pagado:
            for item in p_actualizado.items.select_related("producto"):
                if item.producto_id:
                    prod = Producto.objects.select_for_update().get(pk=item.producto_id)
                    prod.stock = max(0, prod.stock - item.cantidad)
                    prod.save(update_fields=["stock", "actualizado"])
            p_actualizado.estado = Pedido.Estado.PAGADO
            campos_pedido.append("estado")

        p_actualizado.save(update_fields=campos_pedido)

        pago_obj, _ = Pago.objects.update_or_create(
            mp_payment_id=f"GOCUOTAS-{gc_id}",
            defaults={
                "pedido": p_actualizado,
                "estado_mp": Pago.EstadoMP.APPROVED,
                "estado_detalle": detalle_estado,
                "monto": p_actualizado.total,
                "metodo_pago": "GOcuotas (Débito en cuotas)",
                "respuesta_cruda": orden_api,
            },
        )

    if transicion_a_pagado:
        try:
            from pedidos.services.whatsapp import enviar_alerta_venta_whatsapp

            enviar_alerta_venta_whatsapp(
                pedido=p_actualizado,
                pago=pago_obj,
                payment_id=f"GOCUOTAS-{gc_id}",
                async_call=True,
            )
        except Exception as exc:
            logger.warning("[GOcuotas] Aviso al enviar notificación WhatsApp para Pedido #%s: %s", p_actualizado.id, exc)

    return p_actualizado, pago_obj, transicion_a_pagado


@csrf_exempt
def webhook_gocuotas(request):
    """
    Endpoint receptor de notificaciones Webhook de GOcuotas (`POST /webhooks/gocuotas/`).
    1. Valida el payload entrante (`status`, `order_id`/`id`, `order_reference_id`).
    2. Verifica el estado real y el monto en centavos contra la API oficial de GOcuotas.
    3. Si está `approved`, confirma el pedido de manera idempotente y responde HTTP 200 OK.
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Método no permitido."}, status=405)

    if not request.body:
        return JsonResponse({"status": "error", "message": "Payload vacío."}, status=400)

    try:
        datos = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"status": "error", "message": "JSON inválido."}, status=400)

    if not isinstance(datos, dict):
        return JsonResponse({"status": "error", "message": "Formato de payload inválido."}, status=400)

    order_id = datos.get("order_id") or datos.get("id")
    order_reference_id = (
        datos.get("order_reference_id")
        or datos.get("external_reference")
        or (datos.get("order") or {}).get("order_reference_id")
        if isinstance(datos.get("order"), dict)
        else datos.get("order_reference_id") or datos.get("external_reference")
    )
    if not order_id and isinstance(datos.get("order"), dict):
        order_id = datos["order"].get("id")

    status_webhook = str(datos.get("status") or "").strip().lower()

    pedido = _resolver_pedido(
        order_id=str(order_id) if order_id else None,
        order_reference_id=str(order_reference_id) if order_reference_id else None,
    )
    if pedido is None:
        logger.warning(
            "[GOcuotas Webhook] No se encontró Pedido para order_id=%s, order_reference_id=%s.",
            order_id,
            order_reference_id,
        )
        return JsonResponse({"status": "error", "message": "Pedido no encontrado."}, status=404)

    servicio = GoCuotasService()
    if not servicio.tiene_credenciales:
        logger.warning("[GOcuotas Webhook] Recibido webhook pero faltan credenciales en el servidor.")
        return JsonResponse(
            {"status": "error", "message": "Credenciales de GOcuotas no configuradas."},
            status=503,
        )

    # Si el webhook notifica explícitamente 'denied' o 'undefined' y no envía order_id aún,
    # registramos sin marcar como pagado y devolvemos 200 OK para evitar reintentos innecesarios.
    if status_webhook in ("denied", "undefined") and not order_id and not pedido.gocuotas_order_id:
        return JsonResponse(
            {
                "status": "ok",
                "pedido_id": pedido.id,
                "order_status": status_webhook,
                "updated": False,
            },
            status=200,
        )

    # Consultar siempre el estado real contra la API de GOcuotas
    id_consulta = order_id or pedido.gocuotas_order_id
    try:
        if id_consulta:
            orden_oficial = servicio.consultar_orden(id_consulta)
        else:
            orden_oficial = servicio.buscar_orden_por_referencia(str(order_reference_id or pedido.id))
    except GoCuotasError as exc:
        logger.error("[GOcuotas Webhook] Error al verificar orden para Pedido #%s: %s", pedido.id, exc)
        return JsonResponse(
            {"status": "error", "message": "No se pudo verificar la orden contra la API de GOcuotas."},
            status=502,
        )

    if not orden_oficial or not isinstance(orden_oficial, dict):
        logger.warning("[GOcuotas Webhook] Orden no encontrada en API oficial para Pedido #%s.", pedido.id)
        return JsonResponse(
            {"status": "rejected", "message": "No se encontró la orden en la API oficial de GOcuotas."},
            status=400,
        )

    estado_oficial = str(orden_oficial.get("status") or "").strip().lower()
    if estado_oficial != "approved":
        gc_oid = orden_oficial.get("id") or order_id
        if gc_oid and not pedido.gocuotas_order_id:
            pedido.gocuotas_order_id = str(gc_oid)
            pedido.save(update_fields=["gocuotas_order_id", "actualizado"])
        return JsonResponse(
            {
                "status": "ok",
                "pedido_id": pedido.id,
                "order_status": estado_oficial or status_webhook or "pending",
                "updated": False,
            },
            status=200,
        )

    # Validación antifraude de monto en centavos
    if orden_oficial.get("amount_in_cents") is not None:
        try:
            pagado_cents = int(orden_oficial["amount_in_cents"])
            esperado_cents = monto_a_centavos(pedido.total)
        except (TypeError, ValueError):
            return JsonResponse({"status": "rejected", "reason": "Monto inválido en orden de GOcuotas."}, status=400)

        if pagado_cents != esperado_cents:
            logger.warning(
                "[ANTIFRAUDE GOCUOTAS] Discrepancia de monto en Pedido #%s: pagado=%s centavos vs esperado=%s centavos.",
                pedido.id,
                pagado_cents,
                esperado_cents,
            )
            return JsonResponse(
                {
                    "status": "rejected",
                    "reason": f"El monto en centavos ({pagado_cents}) no coincide con el pedido ({esperado_cents}).",
                },
                status=400,
            )

    pedido_act, _, actualizado_ahora = confirmar_pago_gocuotas_idempotente(
        pedido=pedido,
        orden_api=orden_oficial,
        order_id_hint=order_id,
    )

    return JsonResponse(
        {
            "status": "ok",
            "pedido_id": pedido_act.id,
            "order_status": "approved",
            "idempotent_new_transition": actualizado_ahora,
        },
        status=200,
    )


def gocuotas_retorno_exitoso(request):
    """
    Vista de retorno `url_success` de GOcuotas.
    Nunca confía ciegamente en la redirección del navegador: consulta la API de GOcuotas
    antes de dar el pedido por pagado (si el webhook aún no lo había confirmado).
    """
    order_id = (request.GET.get("order_id") or request.GET.get("id") or "").strip()
    order_ref = (request.GET.get("order_reference_id") or "").strip()
    pedido_id_param = (request.GET.get("pedido_id") or "").strip()

    pedido = _resolver_pedido(
        order_id=order_id,
        order_reference_id=order_ref,
        pedido_id_param=pedido_id_param,
        session_pedido_id=request.session.get("ultimo_pedido_id"),
    )

    if pedido and pedido.estado != Pedido.Estado.PAGADO:
        servicio = GoCuotasService()
        if servicio.tiene_credenciales:
            try:
                id_consulta = order_id or pedido.gocuotas_order_id
                if id_consulta:
                    orden_oficial = servicio.consultar_orden(id_consulta)
                else:
                    orden_oficial = servicio.buscar_orden_por_referencia(str(pedido.id))

                if isinstance(orden_oficial, dict) and str(orden_oficial.get("status", "")).lower() == "approved":
                    monto_ok = True
                    if orden_oficial.get("amount_in_cents") is not None:
                        monto_ok = int(orden_oficial["amount_in_cents"]) == monto_a_centavos(pedido.total)
                    if monto_ok:
                        pedido, _, _ = confirmar_pago_gocuotas_idempotente(
                            pedido=pedido,
                            orden_api=orden_oficial,
                            order_id_hint=order_id,
                        )
            except GoCuotasError as exc:
                logger.warning("[GOcuotas Retorno] No se pudo verificar orden en línea para Pedido #%s: %s", pedido.id, exc)

    # Vaciar carrito en sesión tras retorno exitoso
    request.session["carrito"] = {}
    request.session.modified = True

    if pedido:
        pedido.verificar_requiere_fotos(guardar=True)
        if request.user.is_authenticated and not pedido.usuario:
            pedido.usuario = request.user
            pedido.save(update_fields=["usuario", "actualizado"])

    pago_confirmado = bool(pedido and pedido.estado == Pedido.Estado.PAGADO)

    context = {
        "pedido": pedido,
        "items": pedido.items.select_related("producto").all() if pedido else [],
        "payment_id": (pedido.gocuotas_order_id if pedido else "") or order_id,
        "status": "approved" if pago_confirmado else "pending",
        "medio_pago_codigo": "gocuotas",
        "medio_pago_nombre": "GOcuotas (Débito en cuotas)",
        "pago_pendiente_confirmacion": bool(pedido and not pago_confirmado),
        "numero_wsp": NUMERO_WSP,
        "total_items_carrito": 0,
    }
    return render(request, "pago_exitoso.html", context)


def gocuotas_retorno_fallido(request):
    """
    Vista de retorno `url_failure` de GOcuotas cuando el pago es rechazado o cancelado.
    Restaura los ítems del pedido pendiente al carrito en sesión para que el cliente
    pueda reintentar cómodamente con GOcuotas, Mercado Pago o Transferencia.
    """
    order_ref = (request.GET.get("order_reference_id") or "").strip()
    pedido_id_param = (request.GET.get("pedido_id") or "").strip()

    pedido = _resolver_pedido(
        order_reference_id=order_ref,
        pedido_id_param=pedido_id_param,
        session_pedido_id=request.session.get("ultimo_pedido_id"),
    )

    carrito_actual = request.session.get("carrito", {})
    if (
        pedido
        and pedido.estado == Pedido.Estado.PENDIENTE
        and (not isinstance(carrito_actual, dict) or not carrito_actual)
    ):
        restaurado = {}
        for item in pedido.items.select_related("producto").all():
            if item.producto and item.producto.activo and item.producto.hay_stock:
                restaurado[str(item.producto.id)] = min(item.cantidad, item.producto.stock)
        if restaurado:
            request.session["carrito"] = restaurado
            request.session.modified = True
            carrito_actual = restaurado

    total_items = (
        sum(v for v in carrito_actual.values() if isinstance(v, int))
        if isinstance(carrito_actual, dict)
        else 0
    )

    return render(
        request,
        "pago_fallido.html",
        {
            "pedido": pedido,
            "medio_pago_nombre": "GOcuotas",
            "numero_wsp": NUMERO_WSP,
            "total_items_carrito": total_items,
        },
    )
