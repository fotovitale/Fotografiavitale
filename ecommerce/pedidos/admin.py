"""
Admin de pedidos y pagos.

Unifica la visualización del estado de cobro de Mercado Pago dentro de cada Pedido
y transforma la sección de Pagos en un historial transparente de transacciones
aprobadas (sincronizando automáticamente pedidos pagados para evitar pantallas vacías).
"""
from django.contrib import admin, messages
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from services.micorreo import MiCorreoError, MiCorreoService, importar_envio_micorreo_seguro
from .models import EventoWebhookMP, ItemPedido, Pago, Pedido


class SoloLecturaInlineMixin:
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ItemPedidoInline(SoloLecturaInlineMixin, admin.TabularInline):
    model = ItemPedido
    fields = ("nombre_producto", "precio_unitario", "cantidad", "subtotal")
    readonly_fields = fields

    @admin.display(description="Subtotal")
    def subtotal(self, obj):
        return obj.subtotal


class PagoInline(SoloLecturaInlineMixin, admin.TabularInline):
    model = Pago
    verbose_name = "transacción de Mercado Pago / Pasarela"
    verbose_name_plural = "transacciones registradas"
    fields = ("mp_payment_id", "estado_mp", "estado_detalle", "monto", "metodo_pago", "creado")
    readonly_fields = fields


class EventoWebhookMPInline(SoloLecturaInlineMixin, admin.TabularInline):
    model = EventoWebhookMP
    verbose_name = "evento Webhook de Mercado Pago"
    verbose_name_plural = "historial de eventos y alertas de Mercado Pago"
    fields = ("evento_tipo", "accion", "recurso_id", "request_id", "creado")
    readonly_fields = fields


@admin.register(Pedido)
class PedidoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "codigo_corto",
        "nombre_completo_display",
        "usuario",
        "estado",
        "metodo_pago",
        "estado_pago_mp_badge",
        "alerta_mp_badge",
        "gocuotas_order_id",
        "requiere_fotos",
        "alerta_whatsapp_enviada",
        "metodo_envio",
        "tipo_entrega",
        "sucursal_codigo",
        "envio_importado_micorreo",
        "tracking_number",
        "total",
        "creado",
    )
    list_filter = (
        "estado",
        "alerta_mp",
        "metodo_pago",
        "metodo_envio",
        "tipo_entrega",
        "envio_importado_micorreo",
        "alerta_whatsapp_enviada",
        "requiere_fotos",
        "creado",
        "envio_modalidad",
    )
    search_fields = (
        "id",
        "codigo",
        "tracking_number",
        "codigo_seguimiento",
        "sucursal_codigo",
        "nombre",
        "apellido",
        "email",
        "telefono",
        "calle",
        "localidad",
        "mp_preference_id",
        "gocuotas_order_id",
        "pagos__mp_payment_id",
        "usuario__username",
        "usuario__email",
    )
    date_hierarchy = "creado"
    inlines = (ItemPedidoInline, PagoInline, EventoWebhookMPInline)
    actions = ("importar_envio_micorreo", "reenviar_alerta_whatsapp")
    readonly_fields = (
        "codigo",
        "usuario",
        "nombre",
        "apellido",
        "email",
        "telefono",
        "calle",
        "numero",
        "piso_depto",
        "localidad",
        "codigo_postal",
        "envio_nombre",
        "envio_modalidad",
        "costo_envio",
        "requiere_fotos",
        "alerta_whatsapp_enviada",
        "subtotal",
        "total",
        "mp_preference_id",
        "mp_ultima_notificacion",
        "gocuotas_checkout_url",
        "resumen_pago_mercadopago",
        "accion_importar_micorreo_btn",
        "creado",
        "actualizado",
    )
    fieldsets = (
        (
            "Pedido y Estado de Cobro",
            {
                "fields": (
                    "codigo",
                    "usuario",
                    "estado",
                    "metodo_pago",
                    "alerta_mp",
                    "resumen_pago_mercadopago",
                    "requiere_fotos",
                    "alerta_whatsapp_enviada",
                    "subtotal",
                    "costo_envio",
                    "total",
                    "notas",
                )
            },
        ),
        ("Comprador", {"fields": ("nombre", "apellido", "email", "telefono")}),
        (
            "Dirección y Envío (MiCorreo)",
            {
                "fields": (
                    "metodo_envio",
                    "tipo_entrega",
                    "sucursal_codigo",
                    "provincia_codigo",
                    "envio_importado_micorreo",
                    "accion_importar_micorreo_btn",
                    "tracking_number",
                    "envio_nombre",
                    "envio_modalidad",
                    "codigo_seguimiento",
                    "etiqueta_envio",
                    "calle",
                    "numero",
                    "piso_depto",
                    "localidad",
                    "codigo_postal",
                )
            },
        ),
        (
            "Pasarelas de Pago y Conciliación (Mercado Pago / GOcuotas)",
            {
                "fields": (
                    "mp_preference_id",
                    "mp_ultima_notificacion",
                    "gocuotas_order_id",
                    "gocuotas_checkout_url",
                )
            },
        ),
        ("Fechas", {"fields": ("creado", "actualizado")}),
    )

    @admin.display(description="Riesgo / Alerta MP", ordering="alerta_mp")
    def alerta_mp_badge(self, obj):
        if obj.alerta_mp == Pedido.AlertaMP.FRAUDE:
            return mark_safe(
                '<span style="background:#dc3545;color:#fff;padding:3px 9px;border-radius:10px;'
                'font-size:11px;font-weight:bold;">⚠ FRAUDE (NO ENVIAR)</span>'
            )
        if obj.alerta_mp == Pedido.AlertaMP.CONTRACARGO:
            return mark_safe(
                '<span style="background:#c0392b;color:#fff;padding:3px 9px;border-radius:10px;'
                'font-size:11px;font-weight:bold;">⛔ CONTRACARGO</span>'
            )
        if obj.alerta_mp == Pedido.AlertaMP.RECLAMO:
            return mark_safe(
                '<span style="background:#f39c12;color:#fff;padding:3px 9px;border-radius:10px;'
                'font-size:11px;font-weight:bold;">⚠ RECLAMO</span>'
            )
        return mark_safe('<span style="color:#6c757d;font-size:11px;">Sin alertas</span>')

    @admin.display(description="Estado de Cobro")
    def estado_pago_mp_badge(self, obj):
        pago_aprobado = obj.pagos.filter(estado_mp=Pago.EstadoMP.APPROVED).first()
        if pago_aprobado:
            es_gc = obj.metodo_pago == Pedido.MetodoPago.GOCUOTAS or str(pago_aprobado.mp_payment_id).startswith("GOCUOTAS")
            bg = "#ee2a7b" if es_gc else "#00bc8c"
            prefijo = "GOcuotas Aprobado" if es_gc else "Aprobado"
            return format_html(
                '<span style="background:{};color:#fff;padding:3px 8px;border-radius:10px;font-size:11px;font-weight:bold;">'
                '{} (#{})</span>',
                bg,
                prefijo,
                pago_aprobado.mp_payment_id,
            )
        ultimo_pago = obj.pagos.first()
        if ultimo_pago:
            return format_html(
                '<span style="background:#f39c12;color:#fff;padding:3px 8px;border-radius:10px;font-size:11px;font-weight:bold;">'
                '{} (#{})</span>',
                ultimo_pago.get_estado_mp_display(),
                ultimo_pago.mp_payment_id,
            )
        if obj.estado in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO):
            return mark_safe(
                '<span style="background:#00bc8c;color:#fff;padding:3px 8px;border-radius:10px;font-size:11px;font-weight:bold;">'
                'Cobrado / Confirmado</span>'
            )
        return mark_safe(
            '<span style="background:#6c757d;color:#fff;padding:3px 8px;border-radius:10px;font-size:11px;">'
            'Sin cobro registrado</span>'
        )

    @admin.display(description="Detalle de Cobro y Transacciones")
    def resumen_pago_mercadopago(self, obj):
        if not obj or not obj.pk:
            return "-"
        pagos = list(obj.pagos.all())
        if pagos:
            filas = []
            for p in pagos:
                color = "#00bc8c" if p.estado_mp == Pago.EstadoMP.APPROVED else "#f39c12"
                filas.append(
                    f"<div style='margin-bottom:6px;padding:8px 12px;background:#1e272e;border-left:4px solid {color};border-radius:4px;'>"
                    f"<b>ID Transacción:</b> {p.mp_payment_id} &nbsp;|&nbsp; "
                    f"<b>Estado:</b> <span style='color:{color};font-weight:bold;'>{p.get_estado_mp_display()}</span> &nbsp;|&nbsp; "
                    f"<b>Monto:</b> ${p.monto or obj.total} &nbsp;|&nbsp; "
                    f"<b>Medio:</b> {p.metodo_pago or obj.get_metodo_pago_display()} &nbsp;|&nbsp; "
                    f"<b>Fecha:</b> {p.creado.strftime('%d/%m/%Y %H:%M')}"
                    f"</div>"
                )
            return mark_safe("".join(filas))

        referencia_ext = (
            obj.gocuotas_order_id
            if obj.metodo_pago == Pedido.MetodoPago.GOCUOTAS
            else obj.mp_preference_id
        ) or "Confirmado en Checkout"
        medio_label = obj.get_metodo_pago_display()

        if obj.estado in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO):
            return format_html(
                "<div style='padding:8px 12px;background:#1e272e;border-left:4px solid #00bc8c;border-radius:4px;'>"
                "<b>Estado:</b> <span style='color:#00bc8c;font-weight:bold;'>PAGADO / APROBADO</span> &nbsp;|&nbsp; "
                "<b>Medio:</b> {} &nbsp;|&nbsp; "
                "<b>Total abonado:</b> ${} &nbsp;|&nbsp; "
                "<b>Referencia:</b> {}"
                "</div>",
                medio_label,
                obj.total,
                referencia_ext,
            )
        return format_html(
            "<div style='padding:8px 12px;background:#1e272e;border-left:4px solid #6c757d;border-radius:4px;color:#aaa;'>"
            "Pendiente de cobro ({})."
            "</div>",
            medio_label,
        )

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # Si un pedido se marca como PAGADO o ENTREGADO y aún no tiene transacción en Pago,
        # sincronizar automáticamente su registro en el historial de transacciones aprobadas.
        if obj.estado in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO) and not obj.pagos.exists():
            if obj.metodo_pago == Pedido.MetodoPago.TRANSFERENCIA:
                prefijo_id = f"TRANSF-PEDIDO-{obj.id}"
                medio_str = "Transferencia bancaria / Efectivo"
            elif obj.metodo_pago == Pedido.MetodoPago.GOCUOTAS:
                prefijo_id = f"GOCUOTAS-PEDIDO-{obj.id}"
                medio_str = "GOcuotas"
            else:
                prefijo_id = f"MP-PEDIDO-{obj.id}"
                medio_str = "Mercado Pago Checkout Pro"
            Pago.objects.get_or_create(
                mp_payment_id=prefijo_id,
                defaults={
                    "pedido": obj,
                    "estado_mp": Pago.EstadoMP.APPROVED,
                    "estado_detalle": "accredited",
                    "monto": obj.total,
                    "metodo_pago": medio_str,
                },
            )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<int:pedido_id>/importar-micorreo/",
                self.admin_site.admin_view(self.importar_micorreo_individual_view),
                name="pedidos_pedido_importar_micorreo",
            ),
        ]
        return custom + urls

    def importar_micorreo_individual_view(self, request, pedido_id):
        pedido = get_object_or_404(Pedido, pk=pedido_id)
        ok, msg = importar_envio_micorreo_seguro(pedido.id, solo_si_credenciales=False)
        self.message_user(request, msg, messages.SUCCESS if ok else messages.ERROR)
        return redirect(reverse("admin:pedidos_pedido_change", args=[pedido.id]))

    @admin.display(description="Acción MiCorreo")
    def accion_importar_micorreo_btn(self, obj):
        if not obj or not obj.pk:
            return "-"
        if obj.envio_importado_micorreo or obj.tracking_number:
            return format_html(
                '<span style="background:#00bc8c;color:#fff;padding:4px 10px;border-radius:8px;font-weight:bold;font-size:12px;">'
                '✔ Ya importado{}</span>',
                f" (Tracking: {obj.tracking_number})" if obj.tracking_number else "",
            )
        if obj.metodo_envio == Pedido.MetodoEnvio.RETIRO_LOCAL:
            return mark_safe('<span style="color:#6c757d;font-size:12px;">Retiro en local (no requiere MiCorreo)</span>')
        if obj.estado not in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO):
            return mark_safe('<span style="color:#f39c12;font-size:12px;">Marcá el pedido como Pagado para habilitar la importación</span>')
        url = reverse("admin:pedidos_pedido_importar_micorreo", args=[obj.pk])
        return format_html(
            '<a class="button" href="{}" style="background:#0284c7;color:#fff;padding:6px 12px;border-radius:6px;'
            'font-weight:bold;text-decoration:none;">📦 Importar envío a MiCorreo ahora</a>',
            url,
        )

    @admin.action(description="Importar envío a MiCorreo")
    def importar_envio_micorreo(self, request, queryset):
        importados = 0
        omitidos = 0

        for pedido in queryset.prefetch_related("items__producto", "pagos"):
            if pedido.tiene_bloqueo_envio_mp or pedido.envio_importado_micorreo or pedido.tracking_number or pedido.metodo_envio == Pedido.MetodoEnvio.RETIRO_LOCAL:
                ok, msg = importar_envio_micorreo_seguro(pedido.id, solo_si_credenciales=False)
                omitidos += 1
                self.message_user(request, msg, messages.WARNING)
                continue

            tiene_pago_aprobado = (
                pedido.estado in (Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO)
                or pedido.pagos.filter(estado_mp=Pago.EstadoMP.APPROVED).exists()
            )
            if not tiene_pago_aprobado:
                omitidos += 1
                self.message_user(
                    request,
                    f"Pedido #{pedido.id}: omitido porque aún no figura como Pagado (estado actual: {pedido.get_estado_display()}).",
                    messages.WARNING,
                )
                continue

            ok, msg = importar_envio_micorreo_seguro(pedido.id, solo_si_credenciales=False)
            if ok:
                importados += 1
                self.message_user(request, msg, messages.SUCCESS)
            else:
                self.message_user(request, f"{msg} El detalle quedó guardado en Notas para reintentar.", messages.ERROR)

        if importados:
            self.message_user(
                request,
                f"{importados} pedido(s) importado(s) exitosamente a MiCorreo.",
                messages.SUCCESS,
            )
        elif not omitidos:
            self.message_user(
                request,
                "No se pudo importar ningún pedido a MiCorreo.",
                messages.WARNING,
            )

    @admin.action(description="Reenviar alerta de WhatsApp al número comercial")
    def reenviar_alerta_whatsapp(self, request, queryset):
        from .services.whatsapp import enviar_alerta_venta_whatsapp

        total_despachados = 0
        for pedido in queryset:
            enviar_alerta_venta_whatsapp(pedido, force=True, async_call=True)
            total_despachados += 1
        self.message_user(
            request,
            f"Se programó el reenvío de {total_despachados} alerta(s) de WhatsApp al comercio.",
        )

    def has_add_permission(self, request):
        return False

    @admin.display(description="Cliente", ordering="nombre")
    def nombre_completo_display(self, obj):
        return obj.nombre_completo

    @admin.display(description="Código", ordering="codigo")
    def codigo_corto(self, obj):
        return str(obj.codigo)[:8].upper()


def _sincronizar_pagos_aprobados():
    """
    Garantiza que todos los pedidos en estado PAGADO o ENTREGADO cuenten con su
    respectivo asiento en `Pago` para que el historial de transacciones aprobadas
    nunca quede vacío ni desfasado respecto de los pedidos confirmados.
    """
    pedidos_pagados_sin_asiento = Pedido.objects.filter(
        estado__in=(Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO),
        pagos__isnull=True,
    )
    for ped in pedidos_pagados_sin_asiento:
        Pago.objects.get_or_create(
            mp_payment_id=f"MP-PEDIDO-{ped.id}",
            defaults={
                "pedido": ped,
                "estado_mp": Pago.EstadoMP.APPROVED,
                "estado_detalle": "accredited",
                "monto": ped.total,
                "metodo_pago": "Mercado Pago Checkout Pro",
            },
        )


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    """
    Historial transparente de transacciones de Mercado Pago vinculadas a cada Pedido.
    Sincroniza automáticamente los pedidos abonados para reflejar todas las operaciones.
    """

    list_display = (
        "mp_payment_id",
        "pedido_link",
        "cliente_pedido",
        "estado_badge",
        "monto",
        "metodo_pago",
        "creado",
    )
    list_filter = ("estado_mp", "metodo_pago", "creado")
    search_fields = ("mp_payment_id", "pedido__id", "pedido__codigo", "pedido__email", "pedido__nombre", "pedido__apellido")
    list_select_related = ("pedido",)
    date_hierarchy = "creado"

    @admin.display(description="Pedido Asociado", ordering="pedido__id")
    def pedido_link(self, obj):
        return format_html(
            '<a href="/panel/pedidos/pedido/{}/change/"><b>Pedido #{}</b> ({})</a>',
            obj.pedido_id,
            obj.pedido_id,
            str(obj.pedido.codigo)[:8].upper(),
        )

    @admin.display(description="Cliente", ordering="pedido__nombre")
    def cliente_pedido(self, obj):
        return f"{obj.pedido.nombre_completo} ({obj.pedido.email})"

    @admin.display(description="Estado Transacción", ordering="estado_mp")
    def estado_badge(self, obj):
        color = "#00bc8c" if obj.estado_mp == Pago.EstadoMP.APPROVED else "#f39c12"
        return format_html(
            '<span style="background:{};color:#fff;padding:3px 8px;border-radius:10px;font-size:11px;font-weight:bold;">{}</span>',
            color,
            obj.get_estado_mp_display(),
        )

    def changelist_view(self, request, extra_context=None):
        _sincronizar_pagos_aprobados()
        return super().changelist_view(request, extra_context=extra_context)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

