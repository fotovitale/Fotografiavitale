"""Panel de administración del catálogo (pensado para empleados del local)."""
from django.contrib import admin, messages
from django.contrib.sessions.models import Session
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from .models import Categoria, ImagenProducto, Producto, SiteStatistics, VisitanteRecurrente


def _miniatura(imagen, alto=50):
    if not imagen:
        return mark_safe('<span style="color:#999;">Sin foto</span>')
    return format_html(
        '<img src="{}" style="height:{}px;width:auto;border-radius:6px;'
        'object-fit:contain;background:#fff;border:1px solid #ddd;">',
        imagen.url,
        alto,
    )


class ImagenProductoInline(admin.TabularInline):
    model = ImagenProducto
    extra = 1
    fields = ("vista_previa", "imagen", "orden")
    readonly_fields = ("vista_previa",)

    @admin.display(description="Vista previa")
    def vista_previa(self, obj):
        return _miniatura(obj.imagen if obj else None, alto=70)


@admin.register(Categoria)
class CategoriaAdmin(admin.ModelAdmin):
    list_display = ("nombre", "orden", "activa", "cantidad_productos")
    list_editable = ("orden", "activa")
    search_fields = ("nombre",)
    prepopulated_fields = {"slug": ("nombre",)}

    @admin.display(description="Productos")
    def cantidad_productos(self, obj):
        return obj.productos.count()


@admin.register(Producto)
class ProductoAdmin(admin.ModelAdmin):
    # --- Listado ---
    list_display = (
        "miniatura",
        "nombre",
        "categoria",
        "destacado",
        "precio",
        "precio_oferta",
        "stock",
        "estado_stock",
        "vistas",
        "agregados_carrito",
        "requiere_fotos",
        "activo",
    )
    list_display_links = ("miniatura", "nombre")
    # Edición rápida directamente desde la lista:
    list_editable = ("destacado", "precio", "precio_oferta", "stock", "requiere_fotos", "activo")

    list_filter = ("categoria", "requiere_fotos", "activo", "destacado")
    search_fields = ("nombre", "sku", "descripcion")
    list_per_page = 50
    list_select_related = ("categoria",)
    save_on_top = True
    actions = ("marcar_activo", "marcar_inactivo", "marcar_destacado", "quitar_destacado")

    # --- Formulario ---
    prepopulated_fields = {"slug": ("nombre",)}
    readonly_fields = ("vista_previa", "vistas", "agregados_carrito", "creado", "actualizado")
    inlines = (ImagenProductoInline,)
    fieldsets = (
        ("Datos del producto", {"fields": ("nombre", "categoria", "descripcion")}),
        ("Precio y stock", {"fields": (("precio", "precio_oferta"), "stock")}),
        (
            "Dimensiones y peso (MiCorreo)",
            {
                "fields": (("peso_gramos", "alto_cm", "ancho_cm", "largo_cm"),),
                "description": "Valores enteros utilizados para cotizar e importar envíos en Correo Argentino (MiCorreo).",
            },
        ),
        ("Imagen principal", {"fields": ("vista_previa", "imagen")}),
        (
            "Visibilidad y personalización",
            {"fields": ("activo", "destacado", "requiere_fotos", "etiqueta_promo")},
        ),
        (
            "Métricas de Interacción",
            {"fields": (("vistas", "agregados_carrito"),)},
        ),
        (
            "Avanzado",
            {
                "classes": ("collapse",),
                "fields": ("slug", "sku", "creado", "actualizado"),
            },
        ),
    )

    # --- Columnas personalizadas ---
    @admin.display(description="Foto")
    def miniatura(self, obj):
        return _miniatura(obj.imagen)

    @admin.display(description="Vista previa")
    def vista_previa(self, obj):
        return _miniatura(obj.imagen if obj else None, alto=160)

    @admin.display(description="Estado")
    def estado_stock(self, obj):
        if obj.stock == 0:
            return format_html('<b style="color:#c0392b;">{}</b>', "Sin stock")
        if obj.stock_bajo:
            return format_html('<b style="color:#e67e22;">{}</b>', "Stock bajo")
        return format_html('<span style="color:#27ae60;">{}</span>', "OK")

    # --- Acciones masivas ---
    def _actualizar(self, request, queryset, mensaje, **campos):
        n = queryset.update(**campos)
        self.message_user(request, f"{n} producto(s) {mensaje}.", messages.SUCCESS)

    @admin.action(description="Mostrar en la tienda", permissions=["change"])
    def marcar_activo(self, request, queryset):
        self._actualizar(request, queryset, "visibles en la tienda", activo=True)

    @admin.action(description="Ocultar de la tienda", permissions=["change"])
    def marcar_inactivo(self, request, queryset):
        self._actualizar(request, queryset, "ocultos", activo=False)

    @admin.action(description="Marcar como destacado", permissions=["change"])
    def marcar_destacado(self, request, queryset):
        self._actualizar(request, queryset, "marcados como destacados", destacado=True)

    @admin.action(description="Quitar de destacados", permissions=["change"])
    def quitar_destacado(self, request, queryset):
        self._actualizar(request, queryset, "quitados de destacados", destacado=False)


def _calcular_metricas_carritos_activos():
    """
    Inspecciona las sesiones activas (no expiradas) en la base de datos y los
    registros de VisitanteRecurrente para contabilizar cuántos usuarios tienen
    actualmente productos cargados en su carrito de compras (intención de compra).
    """
    ahora = timezone.now()
    carritos_en_sesion = 0
    total_unidades = 0
    detalle_carritos = []

    try:
        sesiones = Session.objects.filter(expire_date__gt=ahora)
        for ses in sesiones:
            try:
                datos = ses.get_decoded()
                carrito = datos.get("carrito", {})
                if isinstance(carrito, dict) and carrito:
                    cant = sum(
                        c if isinstance(c, int) else c.get("cantidad", 1)
                        for c in carrito.values()
                        if isinstance(c, (int, dict))
                    )
                    if cant > 0:
                        carritos_en_sesion += 1
                        total_unidades += cant
                        detalle_carritos.append({
                            "session_key": ses.session_key[:10],
                            "unidades": cant,
                            "tipos_producto": len(carrito),
                            "expira": ses.expire_date,
                        })
            except Exception:
                continue
    except Exception:
        pass

    visitantes_con_carrito = VisitanteRecurrente.objects.filter(tiene_carrito_activo=True).count()
    carritos_activos_total = max(carritos_en_sesion, visitantes_con_carrito)
    return {
        "carritos_activos": carritos_activos_total,
        "total_unidades": total_unidades,
        "detalle_carritos": detalle_carritos[:10],
    }


@admin.register(SiteStatistics)
class SiteStatisticsAdmin(admin.ModelAdmin):
    """
    Panel de administración y Dashboard de Métricas Avanzadas del Sitio (solo lectura):
    1. Contador global de visitas y última actividad.
    2. Usuarios repetidos / recurrentes (contador y listado detallado).
    3. Intención de compra y carritos activos en tiempo real.
    4. Ranking de productos más vistos y con mayor intención de compra (agregados al carrito).
    """

    list_display = (
        "__str__",
        "total_visitas",
        "contador_usuarios_repetidos",
        "contador_carritos_activos",
        "ultima_visita",
    )
    readonly_fields = (
        "total_visitas",
        "ultima_visita",
        "resumen_usuarios_repetidos_html",
        "resumen_intencion_compra_html",
        "ranking_productos_html",
    )
    fieldsets = (
        (
            "1. Métricas Globales de Tráfico",
            {
                "fields": ("total_visitas", "ultima_visita"),
                "description": (
                    "Total acumulado de visitas recibidas en la tienda y catálogo."
                ),
            },
        ),
        (
            "2. Usuarios Repetidos y Recurrentes",
            {
                "fields": ("resumen_usuarios_repetidos_html",),
                "description": (
                    "Contador y listado de usuarios y clientes recurrentes que ingresan frecuentemente a la plataforma."
                ),
            },
        ),
        (
            "3. Intención de Compra y Carritos Activos",
            {
                "fields": ("resumen_intencion_compra_html",),
                "description": (
                    "Métricas en vivo de usuarios activos que tienen actualmente productos cargados en su carrito de compras."
                ),
            },
        ),
        (
            "4. Ranking de Productos Más Vistos y Buscados",
            {
                "fields": ("ranking_productos_html",),
                "description": (
                    "Tabla ordenada según la cantidad de visualizaciones y el nivel de interacción (agregados al carrito / ventas)."
                ),
            },
        ),
    )

    @admin.display(description="Usuarios Repetidos")
    def contador_usuarios_repetidos(self, obj):
        from pedidos.models import Pedido

        recurrentes_visitas = VisitanteRecurrente.objects.filter(total_visitas__gt=1).count()
        emails_repetidos = (
            Pedido.objects.values("email")
            .annotate(total_pedidos=Count("id"))
            .filter(total_pedidos__gt=1)
            .count()
        )
        total = max(recurrentes_visitas, emails_repetidos)
        return format_html('<b style="color:#00bc8c;">{} recurrente(s)</b>', total)

    @admin.display(description="Carritos Activos (Intención)")
    def contador_carritos_activos(self, obj):
        datos = _calcular_metricas_carritos_activos()
        return format_html(
            '<b style="color:#3498db;">{} carrito(s) ({} u.)</b>',
            datos["carritos_activos"],
            datos["total_unidades"],
        )

    @admin.display(description="Usuarios Repetidos / Frecuentes")
    def resumen_usuarios_repetidos_html(self, obj):
        from pedidos.models import Pedido

        visitantes_rep = list(
            VisitanteRecurrente.objects.select_related("usuario")
            .filter(total_visitas__gt=1)
            .order_by("-total_visitas", "-ultima_visita")[:15]
        )
        compradores_rep = list(
            Pedido.objects.values("email", "nombre", "apellido")
            .annotate(total_compras=Count("id"), monto_acumulado=Sum("total"))
            .filter(total_compras__gt=1)
            .order_by("-total_compras")[:10]
        )

        total_recurrentes = len(visitantes_rep) + len(compradores_rep)
        filas_visitantes = []
        for v in visitantes_rep:
            usuario_str = (
                f"{v.usuario.get_full_name() or v.usuario.username} ({v.usuario.email})"
                if v.usuario
                else f"Sesión #{v.identificador[:12]}"
            )
            carrito_badge = (
                f'<span style="color:#2ecc71;font-weight:bold;">Sí ({v.items_en_carrito} u.)</span>'
                if v.tiene_carrito_activo
                else '<span style="color:#888;">No</span>'
            )
            filas_visitantes.append(
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>{usuario_str}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'><b>{v.total_visitas}</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'>{carrito_badge}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>{v.ultima_visita.strftime('%d/%m/%Y %H:%M')}</td>"
                f"</tr>"
            )

        for c in compradores_rep:
            nombre_cli = f"{c.get('nombre', '')} {c.get('apellido', '')}".strip() or "Cliente"
            filas_visitantes.append(
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>{nombre_cli} ({c.get('email')}) <span style='background:#e74c3c;color:#fff;padding:2px 6px;border-radius:4px;font-size:11px;'>Comprador recurrente</span></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'><b>{c.get('total_compras')} compras</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'>${c.get('monto_acumulado')}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>Cliente frecuente</td>"
                f"</tr>"
            )

        cuerpo_tabla = (
            "".join(filas_visitantes)
            if filas_visitantes
            else "<tr><td colspan='4' style='padding:12px;text-align:center;color:#999;'>Aún no se registran usuarios con múltiples ingresos.</td></tr>"
        )

        html = f"""
        <div style="margin-bottom:10px;">
            <span style="font-size:15px;font-weight:bold;color:#00bc8c;">
                Total de Usuarios Recurrentes Identificados: {total_recurrentes}
            </span>
        </div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
                <tr style="background:#2b3035;color:#fff;text-align:left;">
                    <th style="padding:8px;">Usuario / Visitante</th>
                    <th style="padding:8px;text-align:center;">Frecuencia (Ingresos / Compras)</th>
                    <th style="padding:8px;text-align:center;">Carrito Activo / Valor</th>
                    <th style="padding:8px;">Última Actividad</th>
                </tr>
            </thead>
            <tbody>{cuerpo_tabla}</tbody>
        </table>
        """
        return mark_safe(html)

    @admin.display(description="Intención de Compra y Carritos Activos")
    def resumen_intencion_compra_html(self, obj):
        datos = _calcular_metricas_carritos_activos()
        total_intenciones_historico = (
            Producto.objects.aggregate(s=Sum("agregados_carrito"))["s"] or 0
        )

        filas = []
        for det in datos["detalle_carritos"]:
            filas.append(
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>Sesión #{det['session_key']}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'><b>{det['tipos_producto']}</b> producto(s)</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'><b>{det['unidades']}</b> unidad(es)</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>{det['expira'].strftime('%d/%m/%Y %H:%M')}</td>"
                f"</tr>"
            )
        cuerpo = (
            "".join(filas)
            if filas
            else "<tr><td colspan='4' style='padding:12px;text-align:center;color:#999;'>No hay sesiones con productos pendientes en el carrito en este instante.</td></tr>"
        )

        html = f"""
        <div style="display:flex;gap:20px;flex-wrap:wrap;margin-bottom:12px;">
            <div style="background:#1e272e;padding:12px 18px;border-radius:8px;border-left:4px solid #3498db;">
                <div style="font-size:12px;color:#aaa;">Usuarios con Carrito Activo Hoy</div>
                <div style="font-size:20px;font-weight:bold;color:#3498db;">{datos['carritos_activos']} usuario(s)</div>
            </div>
            <div style="background:#1e272e;padding:12px 18px;border-radius:8px;border-left:4px solid #f39c12;">
                <div style="font-size:12px;color:#aaa;">Unidades en Carritos Activos</div>
                <div style="font-size:20px;font-weight:bold;color:#f39c12;">{datos['total_unidades']} unidad(es)</div>
            </div>
            <div style="background:#1e272e;padding:12px 18px;border-radius:8px;border-left:4px solid #2ecc71;">
                <div style="font-size:12px;color:#aaa;">Total Eventos 'Agregar al Carrito'</div>
                <div style="font-size:20px;font-weight:bold;color:#2ecc71;">{total_intenciones_historico} interacción(es)</div>
            </div>
        </div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
                <tr style="background:#2b3035;color:#fff;text-align:left;">
                    <th style="padding:8px;">Sesión Activa</th>
                    <th style="padding:8px;text-align:center;">Referencias en Carrito</th>
                    <th style="padding:8px;text-align:center;">Unidades Totales</th>
                    <th style="padding:8px;">Expiración de Sesión</th>
                </tr>
            </thead>
            <tbody>{cuerpo}</tbody>
        </table>
        """
        return mark_safe(html)

    @admin.display(description="Ranking de Productos Más Vistos y con Mayor Intención de Compra")
    def ranking_productos_html(self, obj):
        productos = list(
            Producto.objects.select_related("categoria")
            .annotate(
                unidades_vendidas=Sum("items_pedido__cantidad"),
                nivel_interaccion=F("vistas") + (F("agregados_carrito") * 3),
            )
            .order_by("-nivel_interaccion", "-vistas", "-agregados_carrito", "-destacado")[:20]
        )

        filas = []
        for idx, prod in enumerate(productos, start=1):
            vendidos = prod.unidades_vendidas or 0
            filas.append(
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;'><b>#{idx}</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'><b>{prod.nombre}</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;'>{prod.categoria.nombre if prod.categoria else '-'}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;color:#3498db;'><b>{prod.vistas}</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;color:#f39c12;'><b>{prod.agregados_carrito}</b></td>"
                f"<td style='padding:8px;border-bottom:1px solid #444;text-align:center;color:#2ecc71;'><b>{vendidos}</b></td>"
                f"</tr>"
            )

        cuerpo = (
            "".join(filas)
            if filas
            else "<tr><td colspan='6' style='padding:12px;text-align:center;color:#999;'>No hay productos registrados.</td></tr>"
        )

        html = f"""
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
                <tr style="background:#2b3035;color:#fff;text-align:left;">
                    <th style="padding:8px;text-align:center;">Pos.</th>
                    <th style="padding:8px;">Producto</th>
                    <th style="padding:8px;">Categoría</th>
                    <th style="padding:8px;text-align:center;">Visualizaciones</th>
                    <th style="padding:8px;text-align:center;">Agregados al Carrito (Intención)</th>
                    <th style="padding:8px;text-align:center;">Unidades Vendidas</th>
                </tr>
            </thead>
            <tbody>{cuerpo}</tbody>
        </table>
        """
        return mark_safe(html)

    def has_add_permission(self, request):
        # Solo se permite agregar si no existe el registro singleton
        return not SiteStatistics.objects.exists()

    def has_delete_permission(self, request, obj=None):
        # Deshabilitar eliminación para no perder el histórico de visitas
        return False

    def changelist_view(self, request, extra_context=None):
        # Asegurar que el registro singleton exista al visualizar el panel
        SiteStatistics.obtener()
        return super().changelist_view(request, extra_context=extra_context)


