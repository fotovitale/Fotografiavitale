from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
import secrets
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, ProtectedError, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from pedidos.models import ItemPedido, Pedido
from pedidos.services.mercadopago import crear_preferencia_mp, credenciales_configuradas
from services.gocuotas import GoCuotasError, GoCuotasService
from services.micorreo import (
    PROVINCIAS_MICORREO,
    MiCorreoError,
    MiCorreoService,
    MiCorreoValidationError,
    inferir_provincia_por_cp,
)
from .forms import RegistroUsuarioForm, LoginUsuarioForm
from .models import Categoria, Producto, SiteStatistics

NUMERO_WSP = "+5492634779824"
BG_CLASSES = ["bg-naranja", "bg-verde", "bg-rojo", "bg-azul"]


def _obtener_total_items_carrito(request):
    """Devuelve la cantidad total acumulada de artículos en el carrito."""
    carrito = request.session.get("carrito", {})
    if isinstance(carrito, dict):
        return sum(
            c if isinstance(c, int) else c.get("cantidad", 1)
            for c in carrito.values()
            if isinstance(c, (int, dict))
        )
    elif isinstance(carrito, list):
        return len(carrito)
    return 0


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
    precio_str = _formatear_precio(producto.precio_efectivo_transferencia)
    precio_normal_str = _formatear_precio(producto.precio) if producto.precio else None
    precio_oferta_str = _formatear_precio(producto.precio_oferta) if producto.en_oferta else None
    precio_lista_val = producto.precio_lista_mp
    precio_lista_str = _formatear_precio(precio_lista_val) if precio_lista_val is not None else None
    fotos = producto.fotos
    imagen_url = fotos[0] if fotos else ""
    wsp_text = f"Hola! Me interesa la promo de {producto.nombre}"
    if producto.precio_final:
        wsp_text += f" por {precio_str}"

    return {
        "id": producto.id,
        "badge": producto.etiqueta_promo or "OFERTA DESTACADA",
        "titulo": producto.nombre,
        "descripcion": producto.descripcion or producto.nombre,
        "precio": precio_str,
        "precio_efectivo": precio_str,
        "precio_lista": precio_lista_str,
        "precio_lista_num": float(precio_lista_val) if precio_lista_val is not None else None,
        "precio_raw": float(producto.precio) if producto.precio is not None else None,
        "precio_normal": precio_normal_str,
        "precio_oferta": precio_oferta_str,
        "en_oferta": producto.en_oferta,
        "imagen": imagen_url,
        "imagenes": fotos,
        "bgClass": BG_CLASSES[index % len(BG_CLASSES)],
        "wspText": wsp_text,
        "stock": producto.stock,
        "hay_stock": producto.hay_stock,
        "se_puede_comprar": producto.se_puede_comprar,
        "requiere_fotos": producto.requiere_fotos,
        "orden": producto.orden,
        "activo": producto.activo,
        "destacado": producto.destacado,
        "categoria_id": producto.categoria_id,
    }


def _serializar_producto(producto):
    precio_efectivo_val = producto.precio_efectivo_transferencia
    precio_lista_val = producto.precio_lista_mp
    precio_str = _formatear_precio(precio_efectivo_val)
    precio_normal_str = _formatear_precio(producto.precio) if producto.precio else None
    precio_oferta_str = _formatear_precio(producto.precio_oferta) if producto.en_oferta else None
    precio_lista_str = _formatear_precio(precio_lista_val) if precio_lista_val is not None else None
    
    # Lista de todas las fotos (usando la propiedad optimizada del modelo)
    fotos = producto.fotos
    imagen_principal = fotos[0] if fotos else ""

    return {
        "id": producto.id,
        "nombre": producto.nombre,
        "categoria": producto.categoria.slug if producto.categoria else "varios",
        "categoria_id": producto.categoria_id,
        "categoria_nombre": producto.categoria.nombre if producto.categoria else "",
        "precio": precio_str,
        "precio_efectivo": precio_str,
        "precio_efectivo_num": float(precio_efectivo_val) if precio_efectivo_val is not None else None,
        "precio_lista": precio_lista_str,
        "precio_lista_num": float(precio_lista_val) if precio_lista_val is not None else None,
        "precio_normal": precio_normal_str,
        "precio_oferta": precio_oferta_str,
        "precio_raw": float(producto.precio) if producto.precio is not None else None,
        "precio_oferta_raw": float(producto.precio_oferta) if producto.precio_oferta is not None else None,
        "en_oferta": producto.en_oferta,
        "precio_num": float(precio_efectivo_val) if precio_efectivo_val is not None else None,
        "stock": producto.stock,
        "hay_stock": producto.hay_stock,
        "se_puede_comprar": producto.se_puede_comprar,
        "requiere_fotos": producto.requiere_fotos,
        "imagen": imagen_principal,
        "imagenes": fotos,
        "descripcion": producto.descripcion or "",
        "destacado": producto.destacado,
        "activo": producto.activo,
        "orden": producto.orden,
        "etiqueta_promo": producto.etiqueta_promo or "",
    }


def _construir_contexto_tienda_unificada(request):
    """
    Construye el contexto completo de la tienda unificada (Hero + Rubros + Catálogo + Promos)
    utilizado tanto en la portada `/` (`index.html`) como en `/catalogo/` (`catalogo.html`).
    """
    categorias = Categoria.objects.filter(activa=True).order_by("orden", "nombre")
    puede_editar = _puede_editar(request)
    modo_edicion = _es_modo_edicion(request)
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
        .prefetch_related("imagenes")
        .order_by("orden", "-id")
    )
    if not promos_qs.exists():
        promos_qs = productos_qs.filter(precio__isnull=False)[:6]
    if not promos_qs.exists():
        promos_qs = productos_qs[:6]

    productos_data = [_serializar_producto(p) for p in productos_qs]
    promos_data = [_serializar_promo(p, i) for i, p in enumerate(promos_qs)]
    categorias_data = [
        {"id": c.id, "slug": c.slug, "nombre": c.nombre}
        for c in categorias
    ]

    codigo_postal = request.POST.get("codigo_postal") or request.GET.get("codigo_postal")
    if codigo_postal:
        codigo_postal = str(codigo_postal).strip()
    opciones_envio = None

    return {
        "categorias": categorias,
        "categorias_json": json.dumps(categorias_data, ensure_ascii=False),
        "productos": productos_qs,
        "productos_json": json.dumps(productos_data, ensure_ascii=False),
        "promos": promos_data,
        "promos_json": json.dumps(promos_data, ensure_ascii=False),
        "numero_wsp": NUMERO_WSP,
        "total_productos": len(productos_data),
        "codigo_postal": codigo_postal,
        "opciones_envio": opciones_envio,
        "total_items_carrito": _obtener_total_items_carrito(request),
        "puede_editar": puede_editar,
        "modo_edicion": modo_edicion,
    }


@ensure_csrf_cookie
def index(request):
    """Portada principal unificada con el catálogo interactivo Mobile-First (`/`)."""
    # Si Mercado Pago redirige a la raíz tras un pago aprobado (fallback de URLs anteriores)
    collection_status = request.GET.get("collection_status") or request.GET.get("status")
    if collection_status == "approved" and (request.GET.get("external_reference") or request.GET.get("preference_id")):
        query_string = request.META.get("QUERY_STRING", "")
        return redirect(f"{reverse('pago_exitoso')}?{query_string}")

    context = _construir_contexto_tienda_unificada(request)
    return render(request, "index.html", context)


@ensure_csrf_cookie
def catalogo(request):
    """Ruta compatible del catálogo (`/catalogo/`) renderizando la misma experiencia unificada."""
    context = _construir_contexto_tienda_unificada(request)
    return render(request, "catalogo.html", context)


def carrito(request):
    """
    Vista del carrito de compras y checkout.
    Integra cotización de envíos con Envíopack y generación de preferencia de Mercado Pago.
    """
    # 1. Procesar modificaciones al carrito (agregar, remover, eliminar, vaciar)
    agregar_id = request.POST.get("agregar") or request.GET.get("agregar")
    remover_id = request.POST.get("remover") or request.GET.get("remover")
    eliminar_id = request.POST.get("eliminar") or request.GET.get("eliminar")
    vaciar = request.POST.get("vaciar") or request.GET.get("vaciar")

    carrito_sesion = request.session.get("carrito", {})
    if not isinstance(carrito_sesion, dict):
        carrito_sesion = {}

    modificado = False
    prod_agregado = None
    if agregar_id and str(agregar_id).isdigit():
        p = Producto.objects.filter(pk=int(agregar_id), activo=True).first()
        if p and p.se_puede_comprar:
            prod_agregado = p
            str_id = str(p.id)
            cant_actual = carrito_sesion.get(str_id, 0)
            if isinstance(cant_actual, dict):
                cant_actual = cant_actual.get("cantidad", 0)
            
            # Permitir cantidad personalizada (ej. desde el modal de Quick View)
            cant_param = request.POST.get("cantidad") or request.GET.get("cantidad")
            try:
                cantidad_a_sumar = max(1, int(cant_param)) if cant_param else 1
            except (ValueError, TypeError):
                cantidad_a_sumar = 1

            nueva_cant = min(p.stock, cant_actual + cantidad_a_sumar)
            if nueva_cant > cant_actual:
                carrito_sesion[str_id] = nueva_cant
                modificado = True
                from django.db.models import F
                Producto.objects.filter(pk=p.pk).update(agregados_carrito=F("agregados_carrito") + 1)

    if remover_id and str(remover_id) in carrito_sesion:
        str_id = str(remover_id)
        if carrito_sesion[str_id] > 1:
            carrito_sesion[str_id] -= 1
        else:
            del carrito_sesion[str_id]
        modificado = True

    if eliminar_id and str(eliminar_id) in carrito_sesion:
        del carrito_sesion[str(eliminar_id)]
        modificado = True

    if vaciar:
        carrito_sesion = {}
        modificado = True

    if modificado:
        request.session["carrito"] = carrito_sesion
        request.session.modified = True

    # 2. Reconstruir lista detallada de productos con doble precio (Efectivo/Transferencia y Lista MP/GOcuotas)
    items_carrito = []
    subtotal_productos = Decimal("0")
    subtotal_lista = Decimal("0")
    cantidad_total_articulos = 0

    if carrito_sesion:
        ids = [int(k) for k in carrito_sesion.keys() if str(k).isdigit()]
        productos_map = {p.id: p for p in Producto.objects.filter(id__in=ids, activo=True)}

        for str_id, cant in carrito_sesion.items():
            if not str(str_id).isdigit():
                continue
            p_id = int(str_id)
            prod = productos_map.get(p_id)
            if prod and prod.precio_efectivo_transferencia:
                cantidad = int(cant) if isinstance(cant, int) else int(cant.get("cantidad", 1))
                precio_ef = prod.precio_efectivo_transferencia
                precio_ls = prod.precio_lista_mp
                sub_ef = precio_ef * Decimal(cantidad)
                sub_ls = precio_ls * Decimal(cantidad)
                subtotal_productos += sub_ef
                subtotal_lista += sub_ls
                cantidad_total_articulos += cantidad
                items_carrito.append({
                    "producto": prod,
                    "cantidad": cantidad,
                    "precio_unitario": precio_ef,
                    "precio_unitario_lista": precio_ls,
                    "subtotal": sub_ef,
                    "subtotal_lista": sub_ls,
                })

    # 3. Interceptar código postal y cotizar Envíopack
    codigo_postal = request.POST.get("codigo_postal") or request.GET.get("codigo_postal")
    opciones_envio = None

    # TODO: El modelo Producto aún no tiene campos de peso y dimensiones (peso, alto, ancho, largo).
    # Temporalmente se usan valores por defecto (ej: peso=1, alto=10, ancho=10, largo=10).
    peso_default = 1.0
    alto_default = 10.0
    ancho_default = 10.0
    largo_default = 10.0

    # Calcular peso y dimensiones totales en base a los productos en el carrito (sesión)
    cantidad_total = 1
    if isinstance(carrito_sesion, dict) and carrito_sesion:
        cantidad_total = sum(
            c if isinstance(c, int) else c.get("cantidad", 1)
            for c in carrito_sesion.values()
            if isinstance(c, (int, dict))
        ) or 1
    elif isinstance(carrito_sesion, list) and carrito_sesion:
        cantidad_total = len(carrito_sesion) or 1

    peso_total = peso_default * cantidad_total
    alto_total = alto_default * cantidad_total
    ancho_total = ancho_default
    largo_total = largo_default

    if codigo_postal:
        codigo_postal = str(codigo_postal).strip()

    # 4. Determinar costo de envío seleccionado
    costo_envio_param = request.POST.get("costo_envio") or request.GET.get("costo_envio")
    envio_nombre = request.POST.get("envio_nombre") or request.GET.get("envio_nombre") or ""

    costo_envio = Decimal("0")
    if costo_envio_param is not None and str(costo_envio_param).strip() != "":
        try:
            costo_envio = Decimal(str(costo_envio_param).replace(",", "."))
            # Persistir en sesión para recordar el envío seleccionado
            request.session["envio_seleccionado"] = {
                "codigo_postal": str(codigo_postal or "").strip(),
                "costo": str(costo_envio),
                "nombre": envio_nombre,
            }
            request.session.modified = True
        except (ValueError, TypeError, ArithmeticError):
            costo_envio = Decimal("0")
    elif request.session.get("envio_seleccionado") and request.session["envio_seleccionado"].get("codigo_postal") == str(codigo_postal or "").strip():
        try:
            saved_envio = request.session["envio_seleccionado"]
            costo_envio = Decimal(str(saved_envio.get("costo", "0")))
            if not envio_nombre:
                envio_nombre = saved_envio.get("nombre", "")
        except (ValueError, TypeError, ArithmeticError):
            pass
    elif opciones_envio and isinstance(opciones_envio, list) and len(opciones_envio) > 0:
        primera_opc = opciones_envio[0]
        val = primera_opc.get("valor") or primera_opc.get("costo") or primera_opc.get("precio")
        if val is not None:
            try:
                costo_envio = Decimal(str(val))
                correo_info = primera_opc.get("correo")
                envio_nombre = (
                    correo_info.get("nombre") if isinstance(correo_info, dict) else correo_info
                ) or "Envíopack"
            except (ValueError, TypeError, ArithmeticError):
                pass

    total_con_envio = subtotal_productos + costo_envio
    total_con_envio_lista = subtotal_lista + costo_envio

    # 5. Generar preferencia de Mercado Pago (productos a precio de lista + envío sin alteración)
    mp_items = []
    for item in items_carrito:
        mp_items.append({
            "id": str(item["producto"].sku or item["producto"].id),
            "title": item["producto"].nombre[:256],
            "quantity": int(item["cantidad"]),
            "unit_price": float(item["precio_unitario_lista"]),
            "currency_id": getattr(settings, "MONEDA", "ARS"),
        })

    # Si hay costo de envío seleccionado, se suma como un ítem a Mercado Pago
    if costo_envio > Decimal("0"):
        mp_items.append({
            "id": "ENVIO",
            "title": f"Costo de Envío ({envio_nombre or 'Envíopack'})",
            "quantity": 1,
            "unit_price": float(costo_envio),
            "currency_id": getattr(settings, "MONEDA", "ARS"),
        })

    mp_preference_url = None
    if mp_items:
        from django.urls import reverse
        try:
            success_url = request.build_absolute_uri(reverse("pago_exitoso"))
        except Exception:
            success_url = request.build_absolute_uri("/pago/exitoso/")
        try:
            cart_url = request.build_absolute_uri(reverse("carrito"))
        except Exception:
            cart_url = request.build_absolute_uri("/carrito/")
        back_urls = {
            "success": success_url,
            "failure": cart_url,
            "pending": success_url,
        }
        resultado_mp = crear_preferencia_mp(
            items=mp_items,
            back_urls=back_urls,
        )
        if resultado_mp:
            mp_preference_url = resultado_mp.get("init_point")
        else:
            print("[CARRITO VIEW] Aviso: mp_preference_url no se pudo generar (crear_preferencia_mp retornó None).")

    # 6. Preparar texto predeterminado para WhatsApp
    lineas_wsp = ["Hola! Quiero coordinar el siguiente pedido en Fotografía Vitale:"]
    for it in items_carrito:
        lineas_wsp.append(f"• {it['cantidad']}x {it['producto'].nombre} - ${int(it['subtotal']):,}".replace(",", "."))
    if codigo_postal:
        lineas_wsp.append(f"Envío a CP {codigo_postal}")
    if costo_envio > Decimal("0"):
        lineas_wsp.append(f"Costo de envío: ${int(costo_envio):,}".replace(",", ".") + f" ({envio_nombre})")
    lineas_wsp.append(f"Total: ${int(total_con_envio):,}".replace(",", "."))
    mensaje_wsp = "\n".join(lineas_wsp)

    gocuotas_habilitado = GoCuotasService().tiene_credenciales
    cuota_gocuotas = (total_con_envio_lista / Decimal("3")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    context = {
        "items_carrito": items_carrito,
        "subtotal_productos": subtotal_productos,
        "subtotal_efectivo": subtotal_productos,
        "subtotal_lista": subtotal_lista,
        "costo_envio": costo_envio,
        "envio_nombre": envio_nombre,
        "total_con_envio": total_con_envio,
        "total_con_envio_lista": total_con_envio_lista,
        "cuota_gocuotas": cuota_gocuotas,
        "codigo_postal": codigo_postal,
        "opciones_envio": opciones_envio,
        "peso_total": peso_total,
        "alto_total": alto_total,
        "ancho_total": ancho_total,
        "largo_total": largo_total,
        "mp_preference_url": mp_preference_url,
        "credenciales_mp": credenciales_configuradas(),
        "credenciales_gocuotas": gocuotas_habilitado,
        "numero_wsp": NUMERO_WSP,
        "mensaje_wsp": mensaje_wsp,
        "total_items_carrito": cantidad_total_articulos,
        "costo_envio_param": costo_envio_param,
    }

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
        return JsonResponse({
            "status": "ok",
            "costo_envio": float(costo_envio),
            "envio_nombre": envio_nombre,
            "total_con_envio": float(total_con_envio),
            "total_con_envio_lista": float(total_con_envio_lista),
            "cuota_gocuotas": float(cuota_gocuotas),
            "subtotal_productos": float(subtotal_productos),
            "subtotal_efectivo": float(subtotal_productos),
            "subtotal_lista": float(subtotal_lista),
            "total_items_carrito": cantidad_total_articulos,
            "nombre_producto": prod_agregado.nombre if prod_agregado else "",
            "mp_preference_url": mp_preference_url,
            "credenciales_mp": credenciales_configuradas(),
            "credenciales_gocuotas": gocuotas_habilitado,
            "mensaje_wsp": mensaje_wsp,
            "numero_wsp": NUMERO_WSP,
        })

    return render(request, "carrito.html", context)


def _entero_seguro(valor, default, minimo=1):
    """Convierte de forma segura un valor (peso/dimensión/cantidad) a entero >= minimo."""
    if valor is None:
        return default
    try:
        if isinstance(valor, bool):
            return default
        if isinstance(valor, int):
            num = valor
        else:
            texto = str(valor).strip().replace(",", ".")
            if not texto:
                return default
            num = int(float(texto))
    except (ValueError, TypeError):
        return default
    return num if num >= minimo else default


def api_cotizar_envio(request):
    """
    Endpoint AJAX (GET/POST) para cotizar envíos con MiCorreo (Correo Argentino).
    Construye la lista de paquetes reales del carrito (`quantity`, `weight`, `height`, `width`, `length`),
    invoca `MiCorreoService().cotizar()` con `deliveredType=None` para obtener tarifas a Domicilio (D)
    y Sucursal (S) en un solo request, y devuelve siempre JSON válido (nunca HTML 500).
    """
    try:
        codigo_postal = (
            request.POST.get("codigo_postal")
            or request.GET.get("codigo_postal")
            or ""
        ).strip()

        if not codigo_postal and request.body:
            try:
                body_data = json.loads(request.body.decode("utf-8"))
                if isinstance(body_data, dict):
                    codigo_postal = str(body_data.get("codigo_postal", "")).strip()
            except Exception:
                pass

        if not codigo_postal:
            return JsonResponse(
                {
                    "ok": False,
                    "status": "error",
                    "exito": False,
                    "error": "Ingresá un código postal válido.",
                    "message": "Ingresá un código postal válido.",
                },
                status=400,
            )

        carrito_sesion = request.session.get("carrito", {})
        if not isinstance(carrito_sesion, dict):
            carrito_sesion = {}

        subtotal_productos = Decimal("0")
        items_micorreo = []
        peso_total_gramos = 0
        volumen_total_cm3 = 0

        if carrito_sesion:
            ids = [int(k) for k in carrito_sesion.keys() if str(k).isdigit()]
            productos_map = {p.id: p for p in Producto.objects.filter(id__in=ids, activo=True)}

            for str_id, cant in carrito_sesion.items():
                elem_cant = (
                    cant
                    if isinstance(cant, int)
                    else (cant.get("cantidad", 1) if isinstance(cant, dict) else 1)
                )
                cantidad_int = _entero_seguro(elem_cant, 1, minimo=1)
                if str(str_id).isdigit():
                    prod = productos_map.get(int(str_id))
                    if prod:
                        if prod.precio_final:
                            subtotal_productos += prod.precio_final * Decimal(cantidad_int)
                        peso_g = _entero_seguro(prod.peso_gramos, 500, minimo=1)
                        alto_cm = _entero_seguro(prod.alto_cm, 15, minimo=1)
                        ancho_cm = _entero_seguro(prod.ancho_cm, 15, minimo=1)
                        largo_cm = _entero_seguro(prod.largo_cm, 15, minimo=1)
                        items_micorreo.append(
                            {
                                "quantity": cantidad_int,
                                "weight": peso_g,
                                "height": alto_cm,
                                "width": ancho_cm,
                                "length": largo_cm,
                            }
                        )
                        peso_total_gramos += peso_g * cantidad_int
                        volumen_total_cm3 += (alto_cm * ancho_cm * largo_cm) * cantidad_int

        if not items_micorreo:
            items_micorreo = [
                {
                    "quantity": 1,
                    "weight": 500,
                    "height": 15,
                    "width": 15,
                    "length": 15,
                }
            ]
            peso_total_gramos = 500
            volumen_total_cm3 = 15 * 15 * 15

        servicio = MiCorreoService()
        try:
            resultado = servicio.cotizar(cp_destino=codigo_postal, items=items_micorreo)
        except MiCorreoValidationError as exc:
            return JsonResponse(
                {"ok": False, "status": "error", "exito": False, "error": str(exc), "message": str(exc)},
                status=400,
            )
        except MiCorreoError as exc:
            msg_err = f"No se pudo cotizar el envío con Correo Argentino: {exc}"
            return JsonResponse(
                {"ok": False, "status": "error", "exito": False, "error": msg_err, "message": msg_err},
                status=502,
            )

        rates_raw = resultado.get("rates") or []
        if not rates_raw:
            msg_sin = "No hay tarifas disponibles en Correo Argentino para ese código postal."
            return JsonResponse(
                {"ok": False, "status": "error", "exito": False, "error": msg_sin, "message": msg_sin},
                status=400,
            )

        rates_formateadas = []
        tarifa_domicilio = None
        tarifa_sucursal = None

        for r in rates_raw:
            dtype = str(r.get("deliveredType") or "D").strip().upper()
            precio = Decimal(str(r.get("price", 0))).quantize(Decimal("0.01"))
            d_min = str(r.get("deliveryTimeMin") or "").strip()
            d_max = str(r.get("deliveryTimeMax") or "").strip()
            if d_min and d_max:
                demora_txt = f"{d_min} a {d_max} días hábiles"
            elif d_max:
                demora_txt = f"Hasta {d_max} días hábiles"
            else:
                demora_txt = "3 a 6 días hábiles"

            etiqueta_def = (
                "Correo Argentino a Sucursal" if dtype == "S" else "Correo Argentino a Domicilio"
            )
            nombre_srv = r.get("productName") or etiqueta_def
            item_rate = {
                "deliveredType": dtype,
                "modalidad": dtype,
                "productType": r.get("productType") or "CP",
                "productName": nombre_srv,
                "price": float(precio),
                "costo": float(precio),
                "deliveryTimeMin": d_min,
                "deliveryTimeMax": d_max,
                "demora_estimada": demora_txt,
            }
            rates_formateadas.append(item_rate)
            if dtype == "D" and tarifa_domicilio is None:
                tarifa_domicilio = item_rate
            elif dtype == "S" and tarifa_sucursal is None:
                tarifa_sucursal = item_rate

        principal = tarifa_domicilio or rates_formateadas[0]
        costo_decimal = Decimal(str(principal["price"])).quantize(Decimal("0.01"))
        servicio_nombre = principal["productName"]
        demora = principal["demora_estimada"]
        modalidad_principal = principal["deliveredType"]
        total_final = subtotal_productos + costo_decimal
        provincia_sugerida = inferir_provincia_por_cp(codigo_postal)

        request.session["envio_seleccionado"] = {
            "codigo_postal": codigo_postal,
            "costo": str(costo_decimal),
            "nombre": servicio_nombre,
            "metodo_envio": "correo_argentino",
            "modalidad": modalidad_principal,
        }
        request.session.modified = True

        return JsonResponse({
            "ok": True,
            "status": "ok",
            "exito": True,
            "modo": resultado.get("modo", "test"),
            "codigo_postal": codigo_postal,
            "provincia_sugerida": provincia_sugerida,
            "rates": rates_formateadas,
            "tarifas": rates_formateadas,
            "domicilio": tarifa_domicilio,
            "sucursal": tarifa_sucursal,
            "costo_envio": float(costo_decimal),
            "costo": float(costo_decimal),
            "subtotal": float(subtotal_productos),
            "total": float(total_final),
            "total_con_envio": float(total_final),
            "servicio": servicio_nombre,
            "demora_estimada": demora,
            "metodo_envio": "correo_argentino",
            "peso_total_gramos": peso_total_gramos,
            "peso_total": round(peso_total_gramos / 1000.0, 3),
            "volumen_total": float(volumen_total_cm3),
        })
    except Exception as exc:
        msg_inesperado = f"Ocurrió un error inesperado al cotizar el envío: {exc}"
        return JsonResponse(
            {"ok": False, "status": "error", "exito": False, "error": msg_inesperado, "message": msg_inesperado},
            status=500,
        )


def api_sucursales_correo(request):
    """
    Endpoint GET `/api/sucursales-correo/?provincia=<codigo>` para poblar el selector
    de sucursales de Correo Argentino cuando el cliente elige 'Retiro en sucursal' (`S`).
    """
    provincia = (request.GET.get("provincia") or "").strip().upper()
    if not provincia:
        return JsonResponse(
            {
                "status": "error",
                "exito": False,
                "message": "El parámetro 'provincia' (código de 1 letra, ej. M) es obligatorio.",
            },
            status=400,
        )

    servicio = MiCorreoService()
    try:
        agencias = servicio.obtener_sucursales(province_code=provincia)
    except MiCorreoValidationError as exc:
        return JsonResponse(
            {"status": "error", "exito": False, "message": str(exc)},
            status=400,
        )
    except MiCorreoError as exc:
        return JsonResponse(
            {
                "status": "error",
                "exito": False,
                "message": f"No se pudieron consultar las sucursales de Correo Argentino: {exc}",
            },
            status=502,
        )

    sucursales = []
    for ag in agencias:
        loc = ag.get("location") or {}
        addr = loc.get("address") or {}
        calle = str(addr.get("streetName") or "").strip()
        altura = str(addr.get("streetNumber") or "").strip()
        localidad = str(addr.get("locality") or addr.get("city") or "").strip()
        cp = str(addr.get("postalCode") or "").strip()
        partes_dir = [p for p in [f"{calle} {altura}".strip(), localidad] if p]
        direccion_legible = ", ".join(partes_dir)
        if cp:
            direccion_legible = f"{direccion_legible} (CP {cp})" if direccion_legible else f"CP {cp}"

        sucursales.append(
            {
                "code": ag.get("code"),
                "name": ag.get("name"),
                "address": direccion_legible,
                "locality": localidad,
                "postalCode": cp,
                "provinceCode": addr.get("provinceCode") or provincia,
                "services": ag.get("services") or {},
                "status": ag.get("status", "ACTIVE"),
            }
        )

    return JsonResponse(
        {
            "status": "ok",
            "exito": True,
            "modo": servicio.env if servicio.tiene_credenciales else "simulado",
            "provincia": provincia,
            "provincia_nombre": PROVINCIAS_MICORREO.get(provincia, ""),
            "sucursales": sucursales,
        }
    )


def api_registrar_vista_producto(request, producto_id):
    """Incrementa de forma atómica el contador de visualizaciones de un producto."""
    from django.db.models import F

    actualizados = Producto.objects.filter(pk=producto_id, activo=True).update(
        vistas=F("vistas") + 1
    )
    return JsonResponse({"status": "ok", "updated": bool(actualizados)})


def checkout(request):
    """
    Procesa el formulario de checkout:
    1. Valida datos de contacto y datos de envío (la dirección es obligatoria solo si es a domicilio).
    2. Guarda el Pedido en estado 'pendiente' junto con los ItemPedido en la base de datos.
    3. Genera la preferencia de Mercado Pago con external_reference = str(pedido.id).
    4. Devuelve la URL de Mercado Pago (init_point) para redirigir al cliente.
    """
    if request.method != "POST":
        return redirect("carrito")

    carrito_sesion = request.session.get("carrito", {})
    if not isinstance(carrito_sesion, dict) or not carrito_sesion:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "error", "message": "Tu carrito actualmente está vacío."}, status=400)
        return redirect("carrito")

    # Determinar primero el medio de pago para aplicar precio Efectivo/Transferencia o Lista (MP/GOcuotas)
    metodo_pago_param = (request.POST.get("metodo_pago") or "").strip().lower()
    if metodo_pago_param in dict(Pedido.MetodoPago.choices):
        metodo_pago = metodo_pago_param
    else:
        metodo_pago = Pedido.MetodoPago.MERCADOPAGO

    usa_precio_lista = metodo_pago in (
        Pedido.MetodoPago.MERCADOPAGO,
        Pedido.MetodoPago.GOCUOTAS,
    )

    # Extraer y validar items del carrito con el precio correspondiente al medio de pago elegido
    ids = [int(k) for k in carrito_sesion.keys() if str(k).isdigit()]
    productos_map = {p.id: p for p in Producto.objects.filter(id__in=ids, activo=True)}

    items_carrito = []
    subtotal_productos = Decimal("0")
    for str_id, cant in carrito_sesion.items():
        if not str(str_id).isdigit():
            continue
        p_id = int(str_id)
        prod = productos_map.get(p_id)
        if prod and prod.precio_efectivo_transferencia:
            cantidad = int(cant) if isinstance(cant, int) else int(cant.get("cantidad", 1))
            precio_unit = prod.precio_lista_mp if usa_precio_lista else prod.precio_efectivo_transferencia
            subtotal = precio_unit * Decimal(cantidad)
            subtotal_productos += subtotal
            items_carrito.append({
                "producto": prod,
                "cantidad": cantidad,
                "precio_unitario": precio_unit,
                "subtotal": subtotal,
            })

    if not items_carrito:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "error", "message": "No se encontraron productos disponibles para comprar."}, status=400)
        return redirect("carrito")

    # Datos del comprador (autocompletar con usuario autenticado si vienen vacíos)
    nombre = request.POST.get("nombre", "").strip()
    apellido = request.POST.get("apellido", "").strip()
    email = request.POST.get("email", "").strip()
    telefono = request.POST.get("telefono", "").strip()

    if request.user.is_authenticated:
        if not nombre:
            nombre = request.user.first_name or request.user.username
        if not apellido:
            apellido = request.user.last_name
        if not email:
            email = request.user.email

    # Datos postales y de entrega
    calle = request.POST.get("calle", "").strip()
    numero = request.POST.get("numero", "").strip()
    piso_depto = request.POST.get("piso_depto", "").strip()
    localidad = request.POST.get("localidad", "").strip()
    codigo_postal = request.POST.get("codigo_postal", "").strip()
    provincia_codigo = (
        request.POST.get("provincia_codigo") or request.POST.get("provincia") or ""
    ).strip().upper()
    sucursal_codigo = (request.POST.get("sucursal_codigo") or "").strip() or None

    # Datos del transporte
    envio_nombre = request.POST.get("envio_nombre", "").strip()
    tipo_entrega_post = request.POST.get("tipo_entrega", "").strip().upper()
    envio_modalidad = (
        request.POST.get("envio_modalidad", "").strip()
        or tipo_entrega_post
        or "D"
    )
    metodo_envio_param = request.POST.get("metodo_envio", "").strip()
    costo_envio_param = request.POST.get("costo_envio", "")

    # Recuperar datos del envío cotizado en sesión si no se enviaron explícitamente en el POST
    envio_sesion = request.session.get("envio_seleccionado", {})
    if not isinstance(envio_sesion, dict):
        envio_sesion = {}

    if not codigo_postal and envio_sesion.get("codigo_postal"):
        codigo_postal = str(envio_sesion.get("codigo_postal")).strip()

    try:
        if costo_envio_param is not None and str(costo_envio_param).strip() != "":
            costo_envio = Decimal(str(costo_envio_param).replace(",", "."))
        elif envio_sesion.get("costo"):
            costo_envio = Decimal(str(envio_sesion.get("costo")).replace(",", "."))
        else:
            costo_envio = Decimal("0")
    except (ValueError, TypeError, ArithmeticError):
        costo_envio = Decimal("0")

    # Si no se pasó costo pero hay un envío de Correo Argentino cotizado en sesión para ese CP
    if (
        costo_envio <= Decimal("0")
        and envio_modalidad.upper() not in ("LOCAL", "L")
        and envio_sesion.get("metodo_envio") == "correo_argentino"
        and envio_sesion.get("costo")
    ):
        try:
            costo_envio = Decimal(str(envio_sesion["costo"]).replace(",", "."))
        except (ValueError, TypeError, ArithmeticError):
            pass

    if not envio_nombre:
        if costo_envio > Decimal("0"):
            envio_nombre = envio_sesion.get("nombre") or "Correo Argentino"
        elif envio_modalidad.upper() in ("LOCAL", "L"):
            envio_nombre = "Retiro por el local"
        else:
            envio_nombre = "Correo Argentino"

    # Determinar metodo_envio para el modelo Pedido
    if metodo_envio_param in dict(Pedido.MetodoEnvio.choices):
        metodo_envio = metodo_envio_param
    elif (
        costo_envio > Decimal("0")
        or "correo argentino" in envio_nombre.lower()
        or envio_sesion.get("metodo_envio") == "correo_argentino"
    ):
        metodo_envio = Pedido.MetodoEnvio.CORREO_ARGENTINO
    elif envio_modalidad.upper() in ("LOCAL", "L") or "local" in envio_nombre.lower():
        metodo_envio = Pedido.MetodoEnvio.RETIRO_LOCAL
    else:
        metodo_envio = Pedido.MetodoEnvio.CORREO_ARGENTINO

    # Determinar tipo_entrega normalizado ('D' domicilio / 'S' sucursal) para MiCorreo
    if metodo_envio == Pedido.MetodoEnvio.RETIRO_LOCAL or envio_modalidad.upper() in ("LOCAL", "L"):
        tipo_entrega_final = ""
    elif tipo_entrega_post == "S" or envio_modalidad.upper() in ("S", "SUCURSAL"):
        tipo_entrega_final = Pedido.TipoEntrega.SUCURSAL
    else:
        tipo_entrega_final = Pedido.TipoEntrega.DOMICILIO

    if not provincia_codigo and codigo_postal:
        provincia_codigo = inferir_provincia_por_cp(codigo_postal)
    if provincia_codigo and provincia_codigo not in PROVINCIAS_MICORREO:
        provincia_codigo = None

    # Validaciones
    errores = []
    if not nombre:
        errores.append("El nombre es obligatorio.")
    if not apellido:
        errores.append("El apellido es obligatorio.")
    if not email:
        errores.append("El email es obligatorio.")
    if not telefono:
        errores.append("El teléfono es obligatorio.")

    # Si el cliente seleccionó retiro en sucursal de Correo Argentino, exigir provincia y sucursal
    es_retiro_sucursal_correo = (
        metodo_envio == Pedido.MetodoEnvio.CORREO_ARGENTINO
        and (
            tipo_entrega_post == "S"
            or (tipo_entrega_final == Pedido.TipoEntrega.SUCURSAL and "correo argentino" in envio_nombre.lower())
        )
    )
    if es_retiro_sucursal_correo:
        if not provincia_codigo or provincia_codigo not in PROVINCIAS_MICORREO:
            errores.append("Seleccioná una provincia válida para el retiro en sucursal.")
        if not sucursal_codigo:
            errores.append("Seleccioná una sucursal de Correo Argentino para el retiro.")

    # La dirección completa es obligatoria si la modalidad es a domicilio ('D' o 'N')
    es_a_domicilio = envio_modalidad.upper() in ("D", "N", "DOMICILIO") or "domicilio" in envio_modalidad.lower()
    if es_a_domicilio:
        if not calle:
            errores.append("La calle es obligatoria para envíos a domicilio.")
        if not numero:
            errores.append("El número es obligatorio para envíos a domicilio.")
        if not localidad:
            errores.append("La localidad es obligatoria para envíos a domicilio.")
        cp_solo_digitos = "".join(ch for ch in codigo_postal if ch.isdigit())
        if len(cp_solo_digitos) < 4:
            errores.append("El código postal (mínimo 4 dígitos) es obligatorio para envíos a domicilio.")
        if not provincia_codigo or provincia_codigo not in PROVINCIAS_MICORREO:
            errores.append("La provincia es obligatoria para envíos a domicilio.")

    if errores:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "error", "message": " ".join(errores), "errores": errores}, status=400)
        return redirect("carrito")

    # Si eligió GOcuotas pero aún no están configuradas las credenciales en .env, devolver mensaje controlado
    gocuotas_srv = GoCuotasService() if metodo_pago == Pedido.MetodoPago.GOCUOTAS else None
    if metodo_pago == Pedido.MetodoPago.GOCUOTAS and not gocuotas_srv.tiene_credenciales:
        msg_gc = (
            "El pago con GOcuotas no se encuentra habilitado en este momento. "
            "Por favor seleccioná Mercado Pago o Transferencia / Efectivo."
        )
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "error", "message": msg_gc}, status=503)
        messages.warning(request, msg_gc)
        return redirect("carrito")

    total_con_envio = subtotal_productos + costo_envio

    from pedidos.models import ItemPedido
    from pedidos.services.mercadopago import crear_preferencia

    # Detectar si algún producto requiere imágenes personalizadas
    requiere_fotos_pedido = any(
        bool(it["producto"] and getattr(it["producto"], "requiere_fotos", False))
        for it in items_carrito
    )
    usuario_pedido = request.user if request.user.is_authenticated else None

    # 1. Guardar el Pedido en la base de datos en estado PENDIENTE
    pedido = Pedido.objects.create(
        usuario=usuario_pedido,
        requiere_fotos=requiere_fotos_pedido,
        nombre=nombre,
        apellido=apellido,
        email=email,
        telefono=telefono,
        calle=calle,
        numero=numero,
        piso_depto=piso_depto,
        localidad=localidad,
        provincia_codigo=provincia_codigo or None,
        codigo_postal=codigo_postal,
        metodo_pago=metodo_pago,
        metodo_envio=metodo_envio,
        tipo_entrega=tipo_entrega_final,
        sucursal_codigo=sucursal_codigo if tipo_entrega_final == "S" else None,
        envio_nombre=envio_nombre,
        envio_modalidad=envio_modalidad,
        costo_envio=costo_envio,
        subtotal=subtotal_productos,
        total=total_con_envio,
        estado=Pedido.Estado.PENDIENTE,
    )

    # 2. Guardar los ítems del pedido
    for it in items_carrito:
        ItemPedido.objects.create(
            pedido=pedido,
            producto=it["producto"],
            nombre_producto=it["producto"].nombre,
            precio_unitario=it["precio_unitario"],
            cantidad=it["cantidad"],
        )
    pedido.verificar_requiere_fotos(guardar=True)

    # 3A. Flujo GOcuotas (API Redirect V1)
    if metodo_pago == Pedido.MetodoPago.GOCUOTAS:
        try:
            checkout_url = gocuotas_srv.crear_checkout(pedido=pedido, request=request)
        except GoCuotasError as exc:
            error_msg = f"No se pudo iniciar el checkout en GOcuotas: {exc}"
            if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
                return JsonResponse({"status": "error", "message": error_msg, "pedido_id": pedido.id}, status=502)
            messages.error(request, error_msg)
            return redirect("carrito")

        request.session["ultimo_pedido_id"] = pedido.id
        request.session["carrito"] = {}
        request.session.modified = True

        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({
                "status": "ok",
                "metodo_pago": "gocuotas",
                "checkout_url": checkout_url,
                "init_point": checkout_url,
                "pedido_id": pedido.id,
                "codigo": str(pedido.codigo),
            })
        return redirect(checkout_url)

    # 3B. Flujo Transferencia / Efectivo en local
    if metodo_pago == Pedido.MetodoPago.TRANSFERENCIA:
        request.session["ultimo_pedido_id"] = pedido.id
        request.session["carrito"] = {}
        request.session.modified = True
        confirm_url = f"{reverse('pago_exitoso')}?pedido_id={pedido.id}&metodo=transferencia"
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({
                "status": "ok",
                "metodo_pago": "transferencia",
                "checkout_url": confirm_url,
                "init_point": confirm_url,
                "pedido_id": pedido.id,
                "codigo": str(pedido.codigo),
            })
        return redirect(confirm_url)

    # 3C. Flujo Mercado Pago (Checkout Pro) pasándole el ID del pedido como external_reference
    init_point = crear_preferencia(
        pedido=pedido,
        request=request,
        costo_envio=costo_envio,
        envio_nombre=envio_nombre,
    )

    if not init_point:
        error_msg = "No se pudo generar la preferencia de Mercado Pago. Revisá las credenciales o la consola del servidor."
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
            return JsonResponse({"status": "error", "message": error_msg, "pedido_id": pedido.id}, status=500)
        return redirect("carrito")

    # Guardar ID del pedido en la sesión para máxima trazabilidad al retornar de Mercado Pago
    request.session["ultimo_pedido_id"] = pedido.id
    # Vaciar el carrito de compras una vez creado el pedido
    request.session["carrito"] = {}
    request.session.modified = True

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.GET.get("format") == "json":
        return JsonResponse({
            "status": "ok",
            "metodo_pago": "mercadopago",
            "checkout_url": init_point,
            "init_point": init_point,
            "pedido_id": pedido.id,
            "codigo": str(pedido.codigo),
        })

    return redirect(init_point)


def pago_exitoso(request):
    """
    Vista de retorno de éxito (Success URL) de Mercado Pago tras un pago aprobado.
    - Extrae exhaustivamente los parámetros de request.GET (payment_id, status, collection_status, external_reference, etc.).
    - Busca el pedido correspondiente con múltiples capas de resolución (external_reference, pedido_id, preference_id, sesión, etc.).
    - Imprime en consola todos los datos para facilitar debugging.
    - Cambia el estado a 'Pagado' (Pedido.Estado.PAGADO).
    - Descuenta la cantidad de cada producto del stock en la base de datos de manera atómica e idempotente.
    - Registra el objeto Pago (si viene payment_id / collection_id).
    - Vacía el carrito de compras de la sesión.
    - Renderiza la plantilla de confirmación de pago (pago_exitoso.html).
    """
    from django.db import transaction
    from pedidos.models import Pedido, Pago

    # 1. Extracción exhaustiva de parámetros de request.GET
    payment_id = (request.GET.get("payment_id") or request.GET.get("collection_id") or "").strip()
    status = (request.GET.get("status") or "").strip().lower()
    collection_status = (request.GET.get("collection_status") or "").strip().lower()
    external_reference = (request.GET.get("external_reference") or "").strip()
    preference_id = (request.GET.get("preference_id") or "").strip()
    pedido_id = (request.GET.get("pedido_id") or "").strip()

    print("\n" + "=" * 65)
    print("[DEBUG PAGO EXITOSO] Petición recibida en URL de retorno de Mercado Pago:")
    print(f"  > request.GET dict completo: {dict(request.GET)}")
    print(f"  > payment_id: '{payment_id}'")
    print(f"  > status: '{status}'")
    print(f"  > collection_status: '{collection_status}'")
    print(f"  > external_reference: '{external_reference}'")
    print(f"  > preference_id: '{preference_id}'")
    print(f"  > pedido_id en URL: '{pedido_id}'")
    print(f"  > ultimo_pedido_id en sesión: '{request.session.get('ultimo_pedido_id')}'")

    # 2. Resolución y búsqueda del Pedido
    pedido = None

    # Capa 1: Búsqueda por external_reference (numérico o UUID)
    if external_reference and external_reference.lower() not in ("null", "none", "undefined", ""):
        if external_reference.isdigit():
            pedido = Pedido.objects.filter(id=int(external_reference)).first()
            if pedido:
                print(f"  [+] Pedido encontrado por external_reference (ID numérico): #{pedido.id}")
        if not pedido:
            try:
                pedido = Pedido.objects.filter(codigo=external_reference).first()
                if pedido:
                    print(f"  [+] Pedido encontrado por external_reference (UUID): #{pedido.id}")
            except Exception:
                pass

    # Capa 2: Búsqueda por pedido_id explícito en GET
    if not pedido and pedido_id and pedido_id.isdigit():
        pedido = Pedido.objects.filter(id=int(pedido_id)).first()
        if pedido:
            print(f"  [+] Pedido encontrado por pedido_id en GET: #{pedido.id}")

    # Capa 3: Búsqueda por preference_id
    if not pedido and preference_id and preference_id.lower() not in ("null", "none", "undefined", ""):
        pedido = Pedido.objects.filter(mp_preference_id=preference_id).first()
        if pedido:
            print(f"  [+] Pedido encontrado por mp_preference_id: #{pedido.id}")

    # Capa 4: Búsqueda por ID guardado en sesión
    if not pedido:
        session_pedido_id = request.session.get("ultimo_pedido_id")
        if session_pedido_id and str(session_pedido_id).isdigit():
            pedido = Pedido.objects.filter(id=int(session_pedido_id)).first()
            if pedido:
                print(f"  [+] Pedido encontrado por sesión (ultimo_pedido_id={session_pedido_id}): #{pedido.id}")

    # Capa 5: Búsqueda por registro previo de Pago
    if not pedido and payment_id and payment_id.isdigit():
        pago_existente = Pago.objects.filter(mp_payment_id=payment_id).select_related("pedido").first()
        if pago_existente:
            pedido = pago_existente.pedido
            print(f"  [+] Pedido encontrado por Pago previo (payment_id={payment_id}): #{pedido.id}")

    # Capa 6: Fallback de seguridad al último pedido pendiente
    if not pedido:
        pedido = Pedido.objects.filter(estado=Pedido.Estado.PENDIENTE).order_by("-creado").first()
        if pedido:
            print(f"  [+] Pedido resuelto por fallback (último pedido pendiente en base de datos): #{pedido.id}")

    print(f"  > Pedido resultante: {pedido} (ID: {getattr(pedido, 'id', None)}, Estado actual: {getattr(pedido, 'estado', None)})")

    # Si es redirección interna por reserva con Transferencia / Efectivo en local,
    # mantener el pedido en estado PENDIENTE de acreditación sin descontar stock automáticamente
    # ni importarlo a MiCorreo hasta que se acredite el pago.
    metodo_get = (request.GET.get("metodo") or "").strip().lower()
    if (
        pedido
        and pedido.metodo_pago == Pedido.MetodoPago.TRANSFERENCIA
        and (metodo_get == "transferencia" or pedido.estado == Pedido.Estado.PENDIENTE)
    ):
        request.session["carrito"] = {}
        request.session.modified = True
        pedido.verificar_requiere_fotos(guardar=True)

        if pedido.metodo_envio == Pedido.MetodoEnvio.RETIRO_LOCAL or (pedido.envio_modalidad or "").upper() == "LOCAL":
            modalidad_wsp = "Retiro por el local"
        elif pedido.tipo_entrega == Pedido.TipoEntrega.SUCURSAL or (pedido.envio_modalidad or "").upper() == "S":
            suc_txt = f" (Sucursal {pedido.sucursal_codigo})" if pedido.sucursal_codigo else ""
            modalidad_wsp = f"Retiro en sucursal Correo Argentino{suc_txt}"
        else:
            modalidad_wsp = f"Envío a domicilio ({pedido.localidad}, CP {pedido.codigo_postal})"

        total_fmt = f"${int(round(pedido.total)):,}".replace(",", ".")
        wsp_comprobante_texto = (
            f"Hola Fotografía Vitale! Envío el comprobante de transferencia de mi Pedido #{pedido.id}.\n"
            f"Cliente: {pedido.nombre_completo}\n"
            f"Total transferido: {total_fmt}\n"
            f"Modalidad de entrega: {modalidad_wsp}"
        )

        return render(
            request,
            "pago_exitoso.html",
            {
                "pedido": pedido,
                "items": pedido.items.select_related("producto").all(),
                "payment_id": "",
                "status": "pending",
                "medio_pago_codigo": "transferencia",
                "medio_pago_nombre": "Transferencia bancaria / Efectivo en local",
                "pago_pendiente_confirmacion": True,
                "numero_wsp": NUMERO_WSP,
                "wsp_comprobante_texto": wsp_comprobante_texto,
                "banco_titular": getattr(settings, "BANCO_TITULAR", "Fotografía Vitale"),
                "banco_alias": getattr(settings, "BANCO_ALIAS", "mauriciovitale.mp"),
                "banco_cbu": getattr(settings, "BANCO_CBU", "Consultar por WhatsApp"),
                "banco_nombre": getattr(settings, "BANCO_NOMBRE", "Cuenta Bancaria"),
                "total_items_carrito": 0,
            },
        )

    # 3. Evaluación de estado de pago aprobado y validación antifraude
    from pedidos.services.mercadopago import consultar_pago_mp

    datos_mp_oficial = None
    if payment_id and payment_id.lower() not in ("null", "none", ""):
        datos_mp_oficial = consultar_pago_mp(payment_id)

    es_rechazado = status in ("rejected", "cancelled", "refunded", "in_mediation", "charged_back") or collection_status in ("rejected", "cancelled", "refunded")
    es_aprobado = not es_rechazado and (
        status in ("approved", "accredited", "authorized")
        or collection_status in ("approved", "accredited", "authorized")
        or (not status and not collection_status)
        or status in ("null", "none", "")
        or collection_status in ("null", "none", "")
    )

    # Si la API oficial de Mercado Pago devolvió datos para este payment_id, validar antifraude
    if isinstance(datos_mp_oficial, dict) and datos_mp_oficial.get("status"):
        estado_api = str(datos_mp_oficial.get("status")).strip().lower()
        if estado_api != "approved":
            es_aprobado = False
            print(f"  [!] ANTIFRAUDE MP: Estado oficial en API es '{estado_api}' (no 'approved').")
        elif pedido and datos_mp_oficial.get("transaction_amount") is not None:
            monto_api = Decimal(str(datos_mp_oficial["transaction_amount"])).quantize(Decimal("0.01"))
            total_bd = Decimal(str(pedido.total)).quantize(Decimal("0.01"))
            if monto_api != total_bd:
                es_aprobado = False
                print(f"  [!] ANTIFRAUDE MP: Monto pagado ({monto_api}) no coincide con total del pedido ({total_bd}).")

    print(f"  > Evaluación condición pago: es_aprobado={es_aprobado} (es_rechazado={es_rechazado})")

    # 4. Actualización a PAGADO y deducción de stock
    if pedido and es_aprobado:
        with transaction.atomic():
            p_actualizado = Pedido.objects.select_for_update().filter(pk=pedido.pk).first()
            if p_actualizado:
                if p_actualizado.estado != Pedido.Estado.PAGADO:
                    print(f"  [*] Descontando stock de productos para Pedido #{p_actualizado.id}:")
                    for item in p_actualizado.items.select_related("producto"):
                        if item.producto_id:
                            prod = Producto.objects.select_for_update().get(pk=item.producto_id)
                            stock_anterior = prod.stock
                            prod.stock = max(0, prod.stock - item.cantidad)
                            prod.save(update_fields=["stock", "actualizado"])
                            print(f"      - '{prod.nombre}' (ID {prod.id}): stock anterior={stock_anterior}, cant={item.cantidad}, nuevo stock={prod.stock}")
                    p_actualizado.estado = Pedido.Estado.PAGADO
                    p_actualizado.save(update_fields=["estado", "actualizado"])
                    pedido = p_actualizado
                    print(f"  [*] ¡Pedido #{p_actualizado.id} actualizado exitosamente a estado PAGADO!")
                else:
                    print(f"  [*] Pedido #{p_actualizado.id} ya se encontraba en estado PAGADO. No se duplica el descuento de stock.")
    else:
        if not pedido:
            print("  [!] ADVERTENCIA: No se encontró ningún Pedido para procesar.")
        if not es_aprobado:
            print(f"  [!] ADVERTENCIA: El pago no fue considerado aprobado (status='{status}', collection_status='{collection_status}').")

    # 5. Registro de Pago en la base de datos (o asiento automático si es aprobado)
    pago_obj = None
    if pedido and (payment_id and payment_id.lower() not in ("null", "none", "") or es_aprobado):
        id_pago_final = (
            str(payment_id)
            if payment_id and payment_id.lower() not in ("null", "none", "")
            else f"MP-PEDIDO-{pedido.id}"
        )
        try:
            pago_obj, _ = Pago.objects.get_or_create(
                mp_payment_id=id_pago_final,
                defaults={
                    "pedido": pedido,
                    "estado_mp": Pago.EstadoMP.APPROVED if es_aprobado else Pago.EstadoMP.PENDING,
                    "monto": pedido.total,
                    "estado_detalle": status or collection_status or "approved",
                    "metodo_pago": "Mercado Pago Checkout Pro",
                }
            )
            print(f"  [*] Objeto Pago #{id_pago_final} registrado en BD.")
        except Exception as e:
            print(f"  [!] Aviso al registrar Pago: {e}")

    # 6. Vaciar el carrito de la sesión
    request.session["carrito"] = {}
    request.session.modified = True
    print("  [*] Carrito de compras vaciado de la sesión.")

    # 7. Notificación automática no bloqueante por WhatsApp al negocio
    if pedido and es_aprobado:
        try:
            from pedidos.services.whatsapp import enviar_alerta_venta_whatsapp
            enviar_alerta_venta_whatsapp(
                pedido=pedido,
                pago=pago_obj,
                payment_id=payment_id,
                async_call=True,
            )
            print(f"  [*] Alerta de WhatsApp despachada para Pedido #{pedido.id}.")
        except Exception as e:
            print(f"  [!] Aviso al disparar alerta de WhatsApp: {e}")

    print("=" * 65 + "\n")

    if pedido:
        pedido.verificar_requiere_fotos(guardar=True)
        if request.user.is_authenticated and not pedido.usuario:
            pedido.usuario = request.user
            pedido.save(update_fields=["usuario", "actualizado"])

    context = {
        "pedido": pedido,
        "items": pedido.items.select_related("producto").all() if pedido else [],
        "payment_id": payment_id,
        "status": status or collection_status,
        "numero_wsp": NUMERO_WSP,
        "total_items_carrito": 0,
    }
    return render(request, "pago_exitoso.html", context)


from django.views.decorators.csrf import csrf_exempt


@csrf_exempt
def webhook_mercadopago(request):
    """
    Vista receptora oficial de notificaciones Webhooks de Mercado Pago (Checkout Pro).

    1. Validación criptográfica HMAC-SHA256 (`x-signature` y `x-request-id` con `MERCADOPAGO_WEBHOOK_SECRET`).
       Si la firma es inválida, loguea el intento y responde HTTP 401.
    2. Procesamiento idempotente de los 5 eventos recomendados de Checkout Pro:
       - `payment` (Pagos)
       - `topic_merchant_order_wh` / `merchant_order` (Órdenes comerciales)
       - `stop_delivery_op_wh` / `delivery_cancellation` (Alertas de fraude)
       - `topic_chargebacks_wh` / `chargebacks` (Contracargos)
       - `topic_claims_integration_wh` / `claims` (Reclamos)
    3. Cualquier otro evento desconocido se registra limpiamente y devuelve HTTP 200 OK
       para evitar reintentos infinitos de Mercado Pago.
    """
    import logging
    from pedidos.models import EventoWebhookMP, Pago, Pedido
    from pedidos.services.mercadopago import (
        confirmar_pago_mp_idempotente,
        consultar_chargeback_mp,
        consultar_claim_mp,
        consultar_merchant_order_mp,
        resolver_pedido_mp,
        validar_firma_webhook_mp,
        verificar_pago_antifraude,
    )

    wh_logger = logging.getLogger(__name__)

    if request.method not in ("POST", "GET"):
        return JsonResponse({"status": "error", "message": "Método no permitido."}, status=405)

    datos = {}
    if request.body:
        try:
            parsed = json.loads(request.body.decode("utf-8"))
            if isinstance(parsed, dict):
                datos = parsed
        except Exception:
            datos = {}

    # 1. Validación criptográfica de firma HMAC-SHA256 (si MERCADOPAGO_WEBHOOK_SECRET está configurada)
    firma_ok, motivo_firma = validar_firma_webhook_mp(request, datos=datos)
    if not firma_ok:
        return JsonResponse(
            {
                "status": "unauthorized",
                "message": motivo_firma,
            },
            status=401,
        )

    data_dict = datos.get("data") if isinstance(datos.get("data"), dict) else {}
    recurso_id = str(
        data_dict.get("id")
        or request.GET.get("data.id")
        or datos.get("id")
        or request.GET.get("id")
        or ""
    ).strip()

    tipo_evento = str(
        datos.get("type")
        or datos.get("topic")
        or request.GET.get("type")
        or request.GET.get("topic")
        or ""
    ).strip().lower()

    accion = str(datos.get("action") or "").strip()
    x_request_id = str(
        request.headers.get("x-request-id")
        or request.META.get("HTTP_X_REQUEST_ID")
        or ""
    ).strip()

    # Compatibilidad con notificaciones de pago donde no se especifica 'type' pero sí 'data.id'
    if not tipo_evento and recurso_id:
        tipo_evento = "payment"

    if not tipo_evento and not recurso_id:
        return JsonResponse(
            {"status": "ignored", "message": "Sin recurso ni tópico para procesar."},
            status=200,
        )

    # ------------------------------------------------------------------
    # EVENTO 1: Pagos (`payment`)
    # ------------------------------------------------------------------
    if tipo_evento in ("payment", "payments"):
        if not recurso_id:
            return JsonResponse(
                {"status": "ignored", "message": "Sin payment_id para verificar."},
                status=200,
            )

        es_valido, datos_pago, pedido, motivo = verificar_pago_antifraude(payment_id=recurso_id)
        EventoWebhookMP.objects.create(
            pedido=pedido,
            evento_tipo=tipo_evento,
            accion=accion,
            recurso_id=recurso_id,
            request_id=x_request_id,
            payload=datos,
            detalle_api=datos_pago if isinstance(datos_pago, dict) else {},
        )

        if not es_valido:
            return JsonResponse(
                {
                    "status": "rejected",
                    "payment_id": recurso_id,
                    "reason": motivo,
                },
                status=400,
            )

        p_actualizado, _, _ = confirmar_pago_mp_idempotente(
            pedido=pedido,
            payment_id=recurso_id,
            datos_pago=datos_pago,
            evento_origen="payment",
        )
        return JsonResponse(
            {
                "status": "ok",
                "event": "payment",
                "pedido_id": p_actualizado.id,
                "payment_id": str(recurso_id),
            },
            status=200,
        )

    # ------------------------------------------------------------------
    # EVENTO 2: Órdenes comerciales (`topic_merchant_order_wh` / `merchant_order`)
    # ------------------------------------------------------------------
    if tipo_evento in ("topic_merchant_order_wh", "merchant_order", "merchant_orders"):
        orden_mp = consultar_merchant_order_mp(recurso_id) or {}
        pedido = resolver_pedido_mp(
            external_reference=orden_mp.get("external_reference") or datos.get("external_reference"),
            preference_id=orden_mp.get("preference_id") or datos.get("preference_id"),
        )
        EventoWebhookMP.objects.create(
            pedido=pedido,
            evento_tipo=tipo_evento,
            accion=accion,
            recurso_id=recurso_id,
            request_id=x_request_id,
            payload=datos,
            detalle_api=orden_mp,
        )

        conciliado = False
        if pedido and orden_mp:
            pagos_mo = orden_mp.get("payments") or []
            pagos_aprobados = [
                p for p in pagos_mo
                if isinstance(p, dict) and str(p.get("status") or "").strip().lower() == "approved"
            ]
            monto_pagado = Decimal(
                str(
                    orden_mp.get("paid_amount")
                    if orden_mp.get("paid_amount") is not None
                    else sum(
                        Decimal(str(p.get("transaction_amount") or p.get("total_paid_amount") or 0))
                        for p in pagos_aprobados
                    )
                )
            ).quantize(Decimal("0.01"))
            total_esperado = Decimal(str(pedido.total)).quantize(Decimal("0.01"))

            if pagos_aprobados and monto_pagado >= total_esperado and total_esperado > Decimal("0"):
                pago_principal = dict(pagos_aprobados[0])
                pago_principal.setdefault("transaction_amount", float(monto_pagado))
                pid_mo = str(pago_principal.get("id") or f"MO-{recurso_id}")
                pedido, _, _ = confirmar_pago_mp_idempotente(
                    pedido=pedido,
                    payment_id=pid_mo,
                    datos_pago=pago_principal,
                    evento_origen="merchant_order",
                )
                conciliado = True
            else:
                pedido.mp_ultima_notificacion = {
                    "evento": tipo_evento,
                    "merchant_order_id": recurso_id,
                    "order_status": orden_mp.get("order_status"),
                    "paid_amount": str(monto_pagado),
                }
                pedido.save(update_fields=["mp_ultima_notificacion", "actualizado"])

        return JsonResponse(
            {
                "status": "ok",
                "event": "merchant_order",
                "pedido_id": pedido.id if pedido else None,
                "reconciled": conciliado,
            },
            status=200,
        )

    # ------------------------------------------------------------------
    # EVENTO 3: Alertas de fraude (`stop_delivery_op_wh` / `delivery_cancellation`)
    # ------------------------------------------------------------------
    if tipo_evento in ("stop_delivery_op_wh", "delivery_cancellation", "fraud_alert"):
        payment_ref = data_dict.get("payment_id") or datos.get("payment_id") or recurso_id
        ext_ref = data_dict.get("external_reference") or datos.get("external_reference")
        pedido = resolver_pedido_mp(external_reference=ext_ref, payment_id=payment_ref)

        if pedido is None and recurso_id:
            orden_aux = consultar_merchant_order_mp(recurso_id)
            if isinstance(orden_aux, dict):
                pedido = resolver_pedido_mp(
                    external_reference=orden_aux.get("external_reference"),
                    preference_id=orden_aux.get("preference_id"),
                )

        EventoWebhookMP.objects.create(
            pedido=pedido,
            evento_tipo=tipo_evento,
            accion=accion,
            recurso_id=recurso_id,
            request_id=x_request_id,
            payload=datos,
        )

        if pedido:
            pedido.alerta_mp = Pedido.AlertaMP.FRAUDE
            pedido.mp_ultima_notificacion = {
                "evento": tipo_evento,
                "alerta": "fraude",
                "accion": accion or "stop_delivery",
                "recurso_id": recurso_id,
                "payment_id": str(payment_ref or ""),
                "payload": datos,
            }
            pedido.save(update_fields=["alerta_mp", "mp_ultima_notificacion", "actualizado"])
            wh_logger.warning(
                "[ALERTA FRAUDE MP] Detener entrega inmediatamente para Pedido #%s (recurso=%s).",
                pedido.id,
                recurso_id,
            )

        return JsonResponse(
            {
                "status": "ok",
                "event": "fraud_alert",
                "pedido_id": pedido.id if pedido else None,
                "alerta_mp": Pedido.AlertaMP.FRAUDE if pedido else None,
            },
            status=200,
        )

    # ------------------------------------------------------------------
    # EVENTO 4: Contracargos (`topic_chargebacks_wh` / `chargebacks`)
    # ------------------------------------------------------------------
    if tipo_evento in ("topic_chargebacks_wh", "chargebacks", "chargeback"):
        cb_api = consultar_chargeback_mp(recurso_id) or {}
        cb_payments = cb_api.get("payments") or []
        primer_pago_cb = None
        if cb_payments:
            p_item = cb_payments[0]
            primer_pago_cb = p_item.get("id") if isinstance(p_item, dict) else p_item

        payment_ref = (
            data_dict.get("payment_id")
            or datos.get("payment_id")
            or cb_api.get("payment_id")
            or primer_pago_cb
        )
        ext_ref = (
            cb_api.get("external_reference")
            or data_dict.get("external_reference")
            or datos.get("external_reference")
        )
        pedido = resolver_pedido_mp(external_reference=ext_ref, payment_id=payment_ref)

        EventoWebhookMP.objects.create(
            pedido=pedido,
            evento_tipo=tipo_evento,
            accion=accion,
            recurso_id=recurso_id,
            request_id=x_request_id,
            payload=datos,
            detalle_api=cb_api,
        )

        if pedido:
            pedido.alerta_mp = Pedido.AlertaMP.CONTRACARGO
            pedido.mp_ultima_notificacion = {
                "evento": tipo_evento,
                "alerta": "contracargo",
                "accion": accion,
                "chargeback_id": recurso_id,
                "payment_id": str(payment_ref or ""),
                "detalle": cb_api or datos,
            }
            pedido.save(update_fields=["alerta_mp", "mp_ultima_notificacion", "actualizado"])
            if payment_ref:
                Pago.objects.filter(pedido=pedido, mp_payment_id=str(payment_ref)).update(
                    estado_mp=Pago.EstadoMP.CHARGED_BACK
                )
            wh_logger.warning(
                "[ALERTA CONTRACARGO MP] Contracargo registrado en Pedido #%s (chargeback_id=%s).",
                pedido.id,
                recurso_id,
            )

        return JsonResponse(
            {
                "status": "ok",
                "event": "chargebacks",
                "pedido_id": pedido.id if pedido else None,
                "alerta_mp": Pedido.AlertaMP.CONTRACARGO if pedido else None,
            },
            status=200,
        )

    # ------------------------------------------------------------------
    # EVENTO 5: Reclamos (`topic_claims_integration_wh` / `claims`)
    # ------------------------------------------------------------------
    if tipo_evento in ("topic_claims_integration_wh", "claims", "claim", "post_purchase"):
        claim_api = consultar_claim_mp(recurso_id) or {}
        payment_ref = (
            data_dict.get("payment_id")
            or datos.get("payment_id")
            or claim_api.get("resource_id")
        )
        ext_ref = (
            claim_api.get("external_reference")
            or data_dict.get("external_reference")
            or datos.get("external_reference")
        )
        pedido = resolver_pedido_mp(external_reference=ext_ref, payment_id=payment_ref)

        if pedido is None and claim_api.get("resource") == "order" and claim_api.get("resource_id"):
            orden_claim = consultar_merchant_order_mp(claim_api["resource_id"])
            if isinstance(orden_claim, dict):
                pedido = resolver_pedido_mp(
                    external_reference=orden_claim.get("external_reference"),
                    preference_id=orden_claim.get("preference_id"),
                )

        EventoWebhookMP.objects.create(
            pedido=pedido,
            evento_tipo=tipo_evento,
            accion=accion,
            recurso_id=recurso_id,
            request_id=x_request_id,
            payload=datos,
            detalle_api=claim_api,
        )

        if pedido:
            # Preservar severidad mayor si ya tenía alerta de fraude o contracargo
            if pedido.alerta_mp not in (Pedido.AlertaMP.FRAUDE, Pedido.AlertaMP.CONTRACARGO):
                pedido.alerta_mp = Pedido.AlertaMP.RECLAMO
            pedido.mp_ultima_notificacion = {
                "evento": tipo_evento,
                "alerta": "reclamo",
                "accion": accion,
                "claim_id": recurso_id,
                "resource_id": str(payment_ref or ""),
                "detalle": claim_api or datos,
            }
            pedido.save(update_fields=["alerta_mp", "mp_ultima_notificacion", "actualizado"])
            wh_logger.info(
                "[RECLAMO MP] Reclamo registrado para Pedido #%s (claim_id=%s).",
                pedido.id,
                recurso_id,
            )

        return JsonResponse(
            {
                "status": "ok",
                "event": "claims",
                "pedido_id": pedido.id if pedido else None,
                "alerta_mp": pedido.alerta_mp if pedido else None,
            },
            status=200,
        )

    # ------------------------------------------------------------------
    # CUALQUIER OTRO EVENTO NO MANEJADO -> Log limpio y 200 OK
    # ------------------------------------------------------------------
    wh_logger.info(
        "[Webhook MP] Evento no manejado recibido (type='%s', id='%s'). Respondiendo 200 OK.",
        tipo_evento,
        recurso_id,
    )
    EventoWebhookMP.objects.create(
        pedido=None,
        evento_tipo=tipo_evento or "unknown",
        accion=accion,
        recurso_id=recurso_id,
        request_id=x_request_id,
        payload=datos,
    )
    return JsonResponse(
        {
            "status": "ignored",
            "event": tipo_evento,
            "message": "Evento registrado correctamente sin acción requerida.",
        },
        status=200,
    )


# ---------------------------------------------------------------------------
# Autenticación y Perfil de Usuario
# ---------------------------------------------------------------------------

def registro_view(request):
    """Vista de registro para nuevos clientes de la tienda."""
    if request.user.is_authenticated:
        return redirect("perfil")

    if request.method == "POST":
        form = RegistroUsuarioForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            # Asociar compras previas realizadas como invitado con este email
            Pedido.objects.filter(usuario__isnull=True, email__iexact=user.email).update(usuario=user)
            messages.success(request, f"¡Bienvenido a Fotografía Vitale, {user.first_name or user.username}! Tu cuenta fue creada con éxito.")
            next_url = request.GET.get("next") or request.POST.get("next") or "perfil"
            return redirect(next_url)
    else:
        form = RegistroUsuarioForm()

    return render(request, "registro.html", {
        "form": form,
        "total_items_carrito": _obtener_total_items_carrito(request),
        "numero_wsp": NUMERO_WSP,
    })


def login_view(request):
    """Vista de inicio de sesión."""
    if request.user.is_authenticated:
        return redirect("perfil")

    if request.method == "POST":
        form = LoginUsuarioForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            # Asociar compras previas realizadas como invitado con este email
            Pedido.objects.filter(usuario__isnull=True, email__iexact=user.email).update(usuario=user)
            messages.success(request, f"¡Hola de nuevo, {user.first_name or user.username}!")
            next_url = request.GET.get("next") or request.POST.get("next") or "perfil"
            return redirect(next_url)
    else:
        form = LoginUsuarioForm(request)

    return render(request, "login.html", {
        "form": form,
        "total_items_carrito": _obtener_total_items_carrito(request),
        "numero_wsp": NUMERO_WSP,
    })


def logout_view(request):
    """Cierre de sesión de usuarios."""
    logout(request)
    messages.info(request, "Has cerrado sesión correctamente. ¡Esperamos verte pronto!")
    return redirect("inicio")


@login_required(login_url="login")
def perfil_view(request):
    """Panel de perfil del usuario con su historial completo de pedidos."""
    # Asociar automáticamente pedidos previos como invitado con este email
    Pedido.objects.filter(usuario__isnull=True, email__iexact=request.user.email).update(usuario=request.user)

    pedidos = (
        Pedido.objects.filter(usuario=request.user)
        .prefetch_related("items__producto", "pagos")
        .order_by("-creado")
    )

    # Actualizar estado de requiere_fotos en cada pedido
    for p in pedidos:
        p.verificar_requiere_fotos(guardar=True)

    return render(request, "perfil.html", {
        "pedidos": pedidos,
        "total_pedidos": pedidos.count(),
        "total_items_carrito": _obtener_total_items_carrito(request),
        "numero_wsp": NUMERO_WSP,
    })


# ---------------------------------------------------------------------------
# Technical SEO, Crawlers y Archivos de Rastreo
# ---------------------------------------------------------------------------

def robots_txt(request):
    """Genera dinámicamente el archivo robots.txt para motores de búsqueda."""
    sitemap_url = request.build_absolute_uri(reverse("sitemap_xml"))
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /panel/",
        "Disallow: /carrito/",
        "Disallow: /checkout/",
        "Disallow: /pago/",
        "Disallow: /perfil/",
        "Disallow: /login/",
        "Disallow: /registro/",
        "",
        f"Sitemap: {sitemap_url}",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


def sitemap_xml(request):
    """Genera dinámicamente el mapa del sitio (sitemap.xml) con URLs canónicas."""
    from django.utils import timezone
    
    base_url = f"{request.scheme}://{request.get_host()}"
    hoy = timezone.now().strftime("%Y-%m-%d")
    
    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        '  <url>',
        f'    <loc>{base_url}{reverse("inicio")}</loc>',
        f'    <lastmod>{hoy}</lastmod>',
        '    <changefreq>daily</changefreq>',
        '    <priority>1.0</priority>',
        '  </url>',
        '  <url>',
        f'    <loc>{base_url}{reverse("catalogo")}</loc>',
        f'    <lastmod>{hoy}</lastmod>',
        '    <changefreq>daily</changefreq>',
        '    <priority>0.9</priority>',
        '  </url>',
    ]
    
    # Categorías activas
    for cat in Categoria.objects.filter(activa=True):
        xml_parts.extend([
            '  <url>',
            f'    <loc>{base_url}{reverse("catalogo")}?cat={cat.slug}</loc>',
            f'    <lastmod>{hoy}</lastmod>',
            '    <changefreq>weekly</changefreq>',
            '    <priority>0.8</priority>',
            '  </url>',
        ])
        
    # Productos activos
    for prod in Producto.objects.filter(activo=True):
        xml_parts.extend([
            '  <url>',
            f'    <loc>{base_url}{reverse("catalogo")}#prod-{prod.id}</loc>',
            f'    <lastmod>{hoy}</lastmod>',
            '    <changefreq>weekly</changefreq>',
            '    <priority>0.7</priority>',
            '  </url>',
        ])
        
    xml_parts.append('</urlset>')
    return HttpResponse("\n".join(xml_parts), content_type="application/xml; charset=utf-8")


def llms_txt(request):
    """
    Archivo estandarizado llms.txt para consumo por modelos de lenguaje e inteligencias artificiales.
    Proporciona un resumen estructurado del negocio, productos y canales de atención.
    """
    base_url = f"{request.scheme}://{request.get_host()}"
    content = f"""# Fotografía Vitale

> Multiespacio fotográfico profesional, tecnología, camping, pesca, caza y cuchillería en San Martín, Mendoza, Argentina.

## Información General
- **Nombre**: Fotografía Vitale
- **Ubicación**: San Martín, Mendoza, Argentina
- **WhatsApp**: +54 9 263 477-9824
- **Email**: fotografiavitale.fv@gmail.com
- **Sitio Web**: {base_url}

## Rubros y Especialidades
1. **Fotografía & Laboratorio Profesional**:
   - Revelado analógico y digital en alta definición.
   - Copias Polaroid personalizadas, fotolibros y cuadros.
   - Gigantografías, lonas e impresiones para fotógrafos y eventos.
   - Personalización: Los clientes envían sus imágenes por WhatsApp indicando el número de pedido.

2. **Tecnología & Computación**:
   - Periféricos gamer (mouse, teclados, auriculares), cables, memorias, almacenamiento y accesorios.

3. **Outdoor, Caza, Pesca & Camping**:
   - Cañas de pescar, reels, linternas tácticas, cuchillería artesanal, termos, carpas y artículos de aventura.

## Modalidades de Compra y Envío
- **Tienda Online**: Catálogo interactivo con carrito integrado y cotización de envíos en tiempo real ({base_url}/catalogo/).
- **Pagos**: Mercado Pago Checkout Pro (tarjetas de crédito, débito, dinero en cuenta) o efectivo en el local.
- **Logística**: Envíos a todo el país mediante Envíopack (a domicilio o sucursal) o retiro sin costo en el local comercial.

## URLs Principales
- Inicio: {base_url}/
- Catálogo: {base_url}/catalogo/
- Carrito de compras: {base_url}/carrito/
"""
    return HttpResponse(content.strip(), content_type="text/markdown; charset=utf-8")


def custom_404_view(request, exception=None):
    """Vista personalizada para páginas no encontradas (Error 404)."""
    return render(request, "404.html", {
        "numero_wsp": NUMERO_WSP,
        "total_items_carrito": _obtener_total_items_carrito(request),
    }, status=404)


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


def _parsear_entero_seguro(raw_val, default, etiqueta, minimo=0):
    """Convierte de forma segura un valor de POST o BD a entero, usando default si está vacío."""
    if raw_val is None:
        return default, None
    texto = str(raw_val).strip()
    if texto == "":
        return default, None
    try:
        valor = int(texto)
    except ValueError:
        return None, f"{etiqueta} debe ser un número entero."
    if valor < minimo:
        return None, f"{etiqueta} debe ser mayor o igual a {minimo}."
    return valor, None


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

    stock, err_stock = _parsear_entero_seguro(request.POST.get("stock"), 0, "El stock", minimo=0)
    if err_stock:
        return None, err_stock

    # Campos numéricos de logística, orden y contadores internos (normaliza POST y posibles strings heredados en BD)
    campos_enteros = [
        ("peso_gramos", 500, "El peso (gramos)", 1),
        ("alto_cm", 15, "El alto (cm)", 1),
        ("ancho_cm", 15, "El ancho (cm)", 1),
        ("largo_cm", 15, "El largo (cm)", 1),
        ("orden", 0, "El orden", 0),
    ]
    for campo, default_val, etiqueta, minimo in campos_enteros:
        valor_actual = getattr(producto, campo, default_val)
        actual_ok, _ = _parsear_entero_seguro(valor_actual, default_val, etiqueta, minimo=minimo)
        fallback = actual_ok if actual_ok is not None else default_val
        if campo in request.POST:
            parsed, err = _parsear_entero_seguro(request.POST.get(campo), fallback, etiqueta, minimo=minimo)
            if err:
                return None, err
            setattr(producto, campo, parsed)
        else:
            setattr(producto, campo, fallback)

    for campo_contador in ("vistas", "agregados_carrito"):
        val_cont, _ = _parsear_entero_seguro(
            getattr(producto, campo_contador, 0), 0, campo_contador, minimo=0
        )
        setattr(producto, campo_contador, val_cont if val_cont is not None else 0)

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
    if producto.precio_oferta is not None and (precio is None or producto.precio_oferta >= precio):
        producto.precio_oferta = None
    producto.stock = stock
    producto.destacado = destacado
    producto.activo = activo
    if producto.sku == "":
        producto.sku = None
    if "descripcion" in request.POST:
        producto.descripcion = (request.POST.get("descripcion") or "").strip()
    if "etiqueta_promo" in request.POST:
        producto.etiqueta_promo = (request.POST.get("etiqueta_promo") or "").strip()[:40]
    if "imagen" in request.FILES:
        producto.imagen = request.FILES["imagen"]

    try:
        producto.full_clean(exclude=["vistas", "agregados_carrito"])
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
    try:
        producto.delete()
    except ProtectedError:
        return JsonResponse(
            {
                "ok": False,
                "error": "Este producto tiene pedidos asociados y no se puede eliminar. Podés pausarlo para ocultarlo de la tienda.",
            },
            status=409,
        )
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

