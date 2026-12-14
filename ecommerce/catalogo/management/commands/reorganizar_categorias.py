"""
Management command idempotente para reorganizar las 9 categorías del catálogo,
reasignar todos los productos existentes, limpiar categorías vacías anteriores
y cargar las descripciones comerciales desde `catalogo/data/descripciones_catalogo.json`.
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, ProtectedError

from catalogo.models import Categoria, Producto

CATEGORIAS_OBJETIVO = [
    ("fotografia", "Fotografía", 1),
    ("soportes", "Soportes para Celular", 2),
    ("armas-accesorios", "Armas y Accesorios", 3),
    ("camping-pesca", "Camping y Pesca", 4),
    ("calculadoras", "Calculadoras", 5),
    ("tecnologia", "Tecnología y Handys", 6),
    ("teclados-mouse", "Teclados y Mouse", 7),
    ("hogar-cocina", "Hogar y Cocina", 8),
    ("salud", "Salud", 9),
    ("seguridad", "Seguridad", 10),
]


def _clasificar_por_nombre(nombre: str) -> str:
    """Clasificador de respaldo por palabras clave si un producto no está en el JSON."""
    n = nombre.lower()
    if any(k in n for k in ("teclado", "mouse")):
        return "teclados-mouse"
    if "calculadora" in n:
        return "calculadoras"
    if any(k in n for k in ("alarma", "timbre", "humo")):
        return "seguridad"
    if any(k in n for k in ("tensiómetro", "tensiometro", "doppler", "nebulizador", "clínico", "clinico", "audífono", "audifono")):
        return "salud"
    if any(k in n for k in ("balanza", "licuadora", "dispenser", "sacacorchos", "batidora", "horno", "cocina", "220v", "despertador")):
        return "hogar-cocina"
    if any(k in n for k in ("caña", "fishing", "spinit", "dawahujing", "piedra de afilar", "afilador", "12v", "cuchillo", "mosqueton", "linterna", "encendedor", "bencina", "butano")) and "picana" not in n:
        return "camping-pesca"
    if any(k in n for k in ("rifle", "pistola", "pistolera", "mira ", "balin", "posta", "garrafita", "inflador", "hidrogel", "pimienta", "picana", "camuflaje", "correas tacticas", "mascara de airsoft", "aceite siliconado", "kit defensa", "kit fox", "cargadores de repuesto", "bÖro".lower(), "boro")):
        return "armas-accesorios"
    if any(k in n for k in ("revelado", "trípode", "tripode", "selfie", "luz led", "mini luz", "filtro", "disparador", "yongnuo", "nikon", "canon", "en-el", "cb-2lfe", "i68+", "lente", "cuadros", "banner", "gigantografia", "promo fotos", "con luz y micrófono")):
        return "fotografia"
    if any(k in n for k in ("soporte", "porta celular", "bracket", "car phone", "silicona holder", "separable 360", "muñequera", "manubrio")) and "laptop" not in n:
        return "soportes"
    return "tecnologia"


class Command(BaseCommand):
    help = "Reorganiza las 9 categorías, reasigna productos y carga descripciones desde JSON."

    def handle(self, *args, **options):
        json_path = Path(settings.BASE_DIR) / "catalogo" / "data" / "descripciones_catalogo.json"
        if not json_path.exists():
            raise CommandError(f"No se encontró el archivo de descripciones: {json_path}")

        descripciones_map = json.loads(json_path.read_text(encoding="utf-8"))

        with transaction.atomic():
            # 1. Asegurar las 9 categorías objetivo con sus nombres y órdenes
            cats = {}
            for slug, nombre, orden in CATEGORIAS_OBJETIVO:
                cat_obj, creado = Categoria.objects.get_or_create(
                    slug=slug,
                    defaults={"nombre": nombre, "orden": orden, "activa": True},
                )
                cambios = []
                if cat_obj.nombre != nombre:
                    cat_obj.nombre = nombre
                    cambios.append("nombre")
                if cat_obj.orden != orden:
                    cat_obj.orden = orden
                    cambios.append("orden")
                if not cat_obj.activa:
                    cat_obj.activa = True
                    cambios.append("activa")
                if cambios:
                    cat_obj.save(update_fields=cambios)
                cats[slug] = cat_obj

            # 2. Reasignar categoría y actualizar descripción de cada producto
            actualizados_cat = 0
            actualizados_desc = 0
            for prod in Producto.objects.select_related("categoria").all():
                info = descripciones_map.get(prod.nombre)
                if info:
                    nuevo_slug = info["categoria"]
                    nueva_desc = info["descripcion"]
                else:
                    nuevo_slug = _clasificar_por_nombre(prod.nombre)
                    nueva_desc = prod.descripcion

                nueva_cat = cats.get(nuevo_slug, cats["tecnologia"])
                fields_to_update = []
                if prod.categoria_id != nueva_cat.id:
                    prod.categoria = nueva_cat
                    fields_to_update.append("categoria")
                    actualizados_cat += 1
                if nueva_desc and prod.descripcion != nueva_desc:
                    prod.descripcion = nueva_desc
                    fields_to_update.append("descripcion")
                    actualizados_desc += 1
                if fields_to_update:
                    prod.save(update_fields=fields_to_update)

            # 3. Limpiar o desactivar categorías viejas vacías (ej. outdoor, varios)
            slugs_validos = {s for s, _, _ in CATEGORIAS_OBJETIVO}
            for old_cat in Categoria.objects.exclude(slug__in=slugs_validos):
                if not old_cat.productos.exists():
                    try:
                        old_cat.delete()
                        self.stdout.write(f"Categoría vacía eliminada: {old_cat.slug}")
                    except ProtectedError:
                        old_cat.activa = False
                        old_cat.save(update_fields=["activa"])
                        self.stdout.write(f"Categoría vacía desactivada: {old_cat.slug}")
                else:
                    old_cat.activa = False
                    old_cat.save(update_fields=["activa"])

        # 4. Resumen final por categoría
        self.stdout.write(
            self.style.SUCCESS(
                f"Reorganización completa -> Categorías reasignadas: {actualizados_cat} | "
                f"Descripciones actualizadas: {actualizados_desc}"
            )
        )
        resumen = (
            Categoria.objects.filter(activa=True)
            .annotate(total=Count("productos"))
            .order_by("orden", "nombre")
        )
        for c in resumen:
            self.stdout.write(f"  - {c.nombre} ({c.slug}): {c.total} productos")
