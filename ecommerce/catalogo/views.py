import json
import os
import secrets
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import authenticate, login
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from pedidos.models import ItemPedido, Pedido
from .models import Categoria, Producto, SiteStatistics

NUMERO_WSP = "+5492634779824"
BG_CLASSES = ["bg-naranja", "bg-verde", "bg-rojo", "bg-azul"]


def _formatear_precio(precio):
    if precio is None:
        return "Consultar"
    entero = int(precio)
    return f"${entero:,}".replace(",", ".")


def _puede_editar(request):
    """True si el usuario es staff/admin o validó la clave de panel en sesión."""
    if request.user.is_authenticated and request.user.is_staff:
        return True
    return bool(request.session.get("panel_autenticado", False))


def _es_modo_edicion(request):
    return _puede_editar(request) and bool(request.session.get("modo_edicion", False))


def _serializar_promo(producto, index=0):
    precio_str = _formatear_precio(producto.precio_final)
    imagen_url = producto.imagen.url if producto.imagen else ""
    wsp_text = f"Hola! Me interesa la promo de {producto.nombre}"
    if producto.precio_final:
        wsp_text += f" por {precio_str}"

    return {
        "id": producto.id,
        "badge": producto.etiqueta_promo or "OFERTA DESTACADA",
        "titulo": producto.nombre,
        "descripcion": producto.descripcion or producto.nombre,
        "precio": precio_str,
        "precio_raw": float(producto.precio) if producto.precio is not None else None,
        "imagen": imagen_url,
        "bgClass": BG_CLASSES[index % len(BG_CLASSES)],
        "wspText": wsp_text,
        "orden": producto.orden,
        "activo": producto.activo,
        "destacado": producto.destacado,
        "stock": producto.stock,
        "categoria_id": producto.categoria_id,
    }


def _serializar_producto(producto):
    precio_str = _formatear_precio(producto.precio_final)
    imagen_principal = producto.imagen.url if producto.imagen else ""

    # Lista de todas las fotos (principal + adicionales)
    fotos = []
    if imagen_principal:
        fotos.append(imagen_principal)
    for img_extra in producto.imagenes.all():
        if img_extra.imagen:
            fotos.append(img_extra.imagen.url)

    return {
        "id": producto.id,
        "nombre": producto.nombre,
        "categoria": producto.categoria.slug if producto.categoria else "varios",
        "categoria_id": producto.categoria_id,
        "categoria_nombre": producto.categoria.nombre if producto.categoria else "Varios",
        "precio": precio_str,
        "precio_num": float(producto.precio_final) if producto.precio_final else None,
        "precio_raw": float(producto.precio) if producto.precio is not None else None,
        "precio_oferta_raw": float(producto.precio_oferta) if producto.precio_oferta is not None else None,
        "stock": producto.stock,
        "hay_stock": producto.hay_stock,
        "imagen": imagen_principal,
        "imagenes": fotos,
        "descripcion": producto.descripcion or "",
        "destacado": producto.destacado,
        "activo": producto.activo,
        "orden": producto.orden,
        "etiqueta_promo": producto.etiqueta_promo or "",
    }


def _contexto_edicion(request):
    categorias = Categoria.objects.filter(activa=True).order_by("orden", "nombre")
    puede_editar = _puede_editar(request)
    modo_edicion = _es_modo_edicion(request)
    categorias_data = [{"id": c.id, "nombre": c.nombre, "slug": c.slug} for c in categorias]
    return {
        "categorias": categorias,
        "categorias_json": json.dumps(categorias_data, ensure_ascii=False),
        "puede_editar": puede_editar,
        "modo_edicion": modo_edicion,
    }


def index(request):
    """Página de inicio (landing / index)."""
    ctx_ed = _contexto_edicion(request)
    modo_edicion = ctx_ed["modo_edicion"]

    filtro_base = {} if modo_edicion else {"activo": True}
    promos_qs = (
        Producto.objects.filter(destacado=True, **filtro_base)
        .select_related("categoria")
        .order_by("orden", "-id")
    )
    if not promos_qs.exists():
        promos_qs = (
            Producto.objects.filter(**filtro_base)
            .select_related("categoria")
            .order_by("orden", "-id")[:6]
        )

    promos_data = [_serializar_promo(p, i) for i, p in enumerate(promos_qs)]

    context = {
        **ctx_ed,
        "promos": promos_data,
        "promos_json": json.dumps(promos_data, ensure_ascii=False),
        "numero_wsp": NUMERO_WSP,
    }
    return render(request, "index.html", context)


def catalogo(request):
    """Página completa del catálogo interactivo."""
    ctx_ed = _contexto_edicion(request)
    modo_edicion = ctx_ed["modo_edicion"]

    filtro_base = {} if modo_edicion else {"activo": True}
    productos_qs = (
        Producto.objects.filter(**filtro_base)
        .select_related("categoria")
        .prefetch_related("imagenes")
        .order_by("orden", "-id")
    )

    promos_qs = (
        Producto.objects.filter(destacado=True, **filtro_base)
        .select_related("categoria")
        .order_by("orden", "-id")
    )
    if not promos_qs.exists():
        promos_qs = productos_qs.filter(precio__isnull=False)[:6]

    productos_data = [_serializar_producto(p) for p in productos_qs]
    promos_data = [_serializar_promo(p, i) for i, p in enumerate(promos_qs)]

    context = {
        **ctx_ed,
        "productos": productos_qs,
        "productos_json": json.dumps(productos_data, ensure_ascii=False),
        "promos": promos_data,
        "promos_json": json.dumps(promos_data, ensure_ascii=False),
        "numero_wsp": NUMERO_WSP,
        "total_productos": len(productos_data),
    }
    return render(request, "catalogo.html", context)


# ---------------------------------------------------------------------------
# Endpoints AJAX de Modo Edición en Contexto
# ---------------------------------------------------------------------------
def _requiere_edicion(view_func):
    def _wrapped(request, *args, **kwargs):
        if not _puede_editar(request):
            return JsonResponse(
                {"ok": False, "requires_auth": True, "error": "No autorizado."},
                status=403,
            )
        return view_func(request, *args, **kwargs)
    return _wrapped


@require_POST
def edicion_login(request):
    """Valida credenciales de staff o clave de panel sin salir de la tienda."""
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {}
    else:
        data = request.POST

    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not password:
        return JsonResponse(
            {"ok": False, "error": "Ingresá la contraseña."}, status=400
        )

    # 1. Autenticación estándar con usuario staff/superuser de Django
    if username:
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active and user.is_staff:
            login(request, user)
            request.session["modo_edicion"] = True
            return JsonResponse({"ok": True, "modo_edicion": True})
        return JsonResponse(
            {"ok": False, "error": "Usuario o contraseña incorrectos, o sin permisos."},
            status=401,
        )

    # 2. Clave opcional de panel único si está configurada en entorno/settings
    panel_pwd = getattr(settings, "PANEL_PASSWORD", None) or os.getenv("PANEL_PASSWORD", "")
    if panel_pwd and secrets.compare_digest(str(password), str(panel_pwd)):
        request.session["panel_autenticado"] = True
        request.session["modo_edicion"] = True
        return JsonResponse({"ok": True, "modo_edicion": True})

    return JsonResponse(
        {"ok": False, "error": "Ingresá tu usuario y contraseña del panel."},
        status=401,
    )


@require_POST
@_requiere_edicion
def edicion_toggle(request):
    """Activa o desactiva el Modo Edición en la sesión."""
    estado_actual = bool(request.session.get("modo_edicion", False))
    nuevo_estado = not estado_actual
    if request.content_type == "application/json":
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
            if "activo" in body:
                nuevo_estado = bool(body["activo"])
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

    request.session["modo_edicion"] = nuevo_estado
    return JsonResponse({"ok": True, "modo_edicion": nuevo_estado})


def _guardar_producto_desde_post(request, producto, es_creacion=False):
    nombre = (request.POST.get("nombre") or "").strip()
    if not nombre:
        return None, "El nombre del producto es obligatorio."

    categoria_id = request.POST.get("categoria")
    categoria = Categoria.objects.filter(pk=categoria_id).first() if categoria_id else None
    if categoria is None:
        return None, "Seleccioná una categoría válida."

    precio_str = (request.POST.get("precio") or "").strip().replace(",", ".")
    precio = None
    if precio_str:
        try:
            precio = Decimal(precio_str)
        except InvalidOperation:
            return None, "El precio ingresado no es válido."
        if precio < Decimal("0.01"):
            return None, "El precio debe ser mayor a 0."

    stock_str = (request.POST.get("stock") or "0").strip()
    try:
        stock = int(stock_str)
    except ValueError:
        return None, "El stock debe ser un número entero."
    if stock < 0:
        return None, "El stock no puede ser negativo."

    destacado_raw = str(request.POST.get("destacado", "")).lower()
    destacado = destacado_raw in ("true", "1", "on", "si", "yes")

    if es_creacion:
        activo_raw = str(request.POST.get("activo", "true")).lower()
    else:
        activo_raw = str(request.POST.get("activo", "true" if producto.activo else "false")).lower()
    activo = activo_raw in ("true", "1", "on", "si", "yes")

    producto.nombre = nombre
    producto.categoria = categoria
    producto.precio = precio
    producto.stock = stock
    producto.destacado = destacado
    producto.activo = activo
    if "descripcion" in request.POST:
        producto.descripcion = (request.POST.get("descripcion") or "").strip()
    if "etiqueta_promo" in request.POST:
        producto.etiqueta_promo = (request.POST.get("etiqueta_promo") or "").strip()[:40]
    if "imagen" in request.FILES:
        producto.imagen = request.FILES["imagen"]

    try:
        producto.full_clean()
    except ValidationError as exc:
        return None, "; ".join(exc.messages)

    producto.save()
    return producto, None


@require_POST
@_requiere_edicion
def edicion_producto_crear(request):
    """Crea un producto nuevo al final del orden."""
    producto = Producto()
    guardado, error = _guardar_producto_desde_post(request, producto, es_creacion=True)
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse(
        {
            "ok": True,
            "producto": _serializar_producto(guardado),
            "promo": _serializar_promo(guardado),
        },
        status=201,
    )


@require_POST
@_requiere_edicion
def edicion_producto_editar(request, pk):
    """Actualiza un producto existente y devuelve su representación serializada."""
    producto = get_object_or_404(Producto, pk=pk)
    guardado, error = _guardar_producto_desde_post(request, producto, es_creacion=False)
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse(
        {
            "ok": True,
            "producto": _serializar_producto(guardado),
            "promo": _serializar_promo(guardado),
        }
    )


@require_POST
@_requiere_edicion
def edicion_producto_estado(request, pk):
    """Pausa o reactiva un producto al instante."""
    producto = get_object_or_404(Producto, pk=pk)
    producto.activo = not producto.activo
    producto.save(update_fields=["activo", "actualizado"])
    return JsonResponse(
        {
            "ok": True,
            "id": producto.id,
            "activo": producto.activo,
            "producto": _serializar_producto(producto),
        }
    )


@require_POST
@_requiere_edicion
def edicion_producto_eliminar(request, pk):
    """Elimina un producto al instante."""
    producto = get_object_or_404(Producto, pk=pk)
    prod_id = producto.id
    producto.delete()
    return JsonResponse({"ok": True, "id": prod_id})


@require_POST
@_requiere_edicion
def edicion_productos_reordenar(request):
    """Persiste el nuevo orden de los productos arrastrados (carrusel o grilla)."""
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "JSON inválido."}, status=400)

    raw_ids = data.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return JsonResponse({"ok": False, "error": "Lista de IDs requerida."}, status=400)

    ids = []
    seen = set()
    for val in raw_ids:
        try:
            pid = int(val)
        except (TypeError, ValueError):
            continue
        if pid not in seen:
            seen.add(pid)
            ids.append(pid)

    if not ids:
        return JsonResponse({"ok": False, "error": "IDs inválidos."}, status=400)

    prods_map = {p.id: p for p in Producto.objects.filter(id__in=ids)}
    ordered = [prods_map[pid] for pid in ids if pid in prods_map]
    if not ordered:
        return JsonResponse({"ok": False, "error": "No se encontraron productos."}, status=404)

    slots = sorted(p.orden for p in ordered)
    for i in range(len(slots)):
        if slots[i] <= 0 or (i > 0 and slots[i] <= slots[i - 1]):
            slots[i] = (slots[i - 1] + 1) if i > 0 else 1

    for prod, nuevo_orden in zip(ordered, slots):
        prod.orden = nuevo_orden

    with transaction.atomic():
        Producto.objects.bulk_update(ordered, ["orden"])

    return JsonResponse(
        {"ok": True, "orden": [{"id": p.id, "orden": p.orden} for p in ordered]}
    )


@require_GET
@_requiere_edicion
def edicion_metricas(request):
    """Devuelve métricas clave del negocio para el drawer oculto de Modo Edición."""
    hoy = timezone.localdate()
    estados_pagados = [Pedido.Estado.PAGADO, Pedido.Estado.ENTREGADO]
    pedidos_pagados_qs = Pedido.objects.filter(estado__in=estados_pagados)

    ventas_hoy = pedidos_pagados_qs.filter(creado__date=hoy).aggregate(
        cantidad=Count("id"),
        total=Coalesce(Sum("total"), Decimal("0")),
    )
    ventas_mes = pedidos_pagados_qs.filter(
        creado__year=hoy.year, creado__month=hoy.month
    ).aggregate(
        cantidad=Count("id"),
        total=Coalesce(Sum("total"), Decimal("0")),
    )
    total_recaudado = pedidos_pagados_qs.aggregate(
        total=Coalesce(Sum("total"), Decimal("0"))
    )["total"]

    pedidos_pendientes = Pedido.objects.filter(estado=Pedido.Estado.PENDIENTE).count()
    pedidos_pagados = Pedido.objects.filter(estado=Pedido.Estado.PAGADO).count()
    pedidos_entregados = Pedido.objects.filter(estado=Pedido.Estado.ENTREGADO).count()

    mas_vendidos_qs = (
        ItemPedido.objects.filter(pedido__estado__in=estados_pagados)
        .values("nombre_producto")
        .annotate(
            unidades=Coalesce(Sum("cantidad"), 0),
            recaudado=Coalesce(Sum(F("precio_unitario") * F("cantidad")), Decimal("0")),
        )
        .order_by("-unidades")[:5]
    )
    mas_vendidos = [
        {
            "nombre": item["nombre_producto"] or "Producto",
            "unidades": int(item["unidades"]),
            "recaudado": _formatear_precio(item["recaudado"]),
        }
        for item in mas_vendidos_qs
    ]

    umbral = getattr(settings, "STOCK_BAJO_UMBRAL", 2)
    bajo_stock_qs = (
        Producto.objects.filter(activo=True, stock__lte=umbral)
        .select_related("categoria")
        .order_by("stock", "nombre")[:12]
    )
    bajo_stock = [
        {
            "id": p.id,
            "nombre": p.nombre,
            "stock": p.stock,
            "categoria": p.categoria.nombre if p.categoria else "",
        }
        for p in bajo_stock_qs
    ]

    total_visitas = SiteStatistics.obtener().total_visitas

    return JsonResponse(
        {
            "ok": True,
            "ventas_hoy": {
                "cantidad": int(ventas_hoy["cantidad"]),
                "total": _formatear_precio(ventas_hoy["total"]),
            },
            "ventas_mes": {
                "cantidad": int(ventas_mes["cantidad"]),
                "total": _formatear_precio(ventas_mes["total"]),
            },
            "total_recaudado": _formatear_precio(total_recaudado),
            "pedidos": {
                "pendientes": pedidos_pendientes,
                "pagados": pedidos_pagados,
                "entregados": pedidos_entregados,
            },
            "mas_vendidos": mas_vendidos,
            "bajo_stock": bajo_stock,
            "umbral_stock": umbral,
            "total_visitas": total_visitas,
        }
    )
