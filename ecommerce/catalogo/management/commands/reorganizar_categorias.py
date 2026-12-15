"""
Management command idempotente para reorganizar las 10 categorías del catálogo
en su orden personalizado (1 al 10), auditar y reasignar todos los productos
existentes (incluyendo productos cargados manualmente en producción), limpiar
categorías vacías anteriores y cargar las descripciones desde
`catalogo/data/descripciones_catalogo.json`.
"""
import json
import re
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Count, ProtectedError

from catalogo.models import Categoria, Producto, generar_slug_unico

RENOMBRES_SEGUROS = {
    "linterna/picana electrica": "Linterna Táctica para Defensa Personal Antirrobo",
    "picana electrica manopla": "Linterna para Defensa Personal Antirrobo Modelo Manopla",
    "picana electricaanillo": "Linterna para Defensa Personal Antirrobo Modelo Anillo",
    "picana electrica anillo": "Linterna para Defensa Personal Antirrobo Modelo Anillo",
    "picana electrica usb chargue": "Linterna para Defensa Personal Antirrobo Recargable USB",
    "picana electrica usb charge": "Linterna para Defensa Personal Antirrobo Recargable USB",
    "picana electrica llave de auto": "Linterna para Defensa Personal Antirrobo Modelo Llave de Auto",
}

CATEGORIAS_OBJETIVO = [
    ("armas-accesorios", "Armas y Accesorios", 1),
    ("seguridad", "Seguridad", 2),
    ("fotografia", "Fotografía", 3),
    ("camping-pesca", "Camping y Pesca", 4),
    ("tecnologia", "Tecnología y Handys", 5),
    ("teclados-mouse", "Teclados y Mouse", 6),
    ("soportes", "Soportes para Celular", 7),
    ("calculadoras", "Calculadoras", 8),
    ("hogar-cocina", "Hogar y Cocina", 9),
    ("salud", "Salud", 10),
]


def _clasificar_por_nombre(nombre: str) -> str:
    """Clasificador por palabras clave para auditar y ubicar productos nuevos o manuales."""
    n = nombre.lower()

    # 1. Teclados y Mouse (incluye mouse pads)
    if any(k in n for k in ("teclado", "mouse")):
        return "teclados-mouse"

    # 2. Calculadoras
    if "calculadora" in n:
        return "calculadoras"

    # 3. Seguridad (alarmas, timbres, humo, PoE cámaras IP)
    if any(k in n for k in ("alarma", "timbre", "humo", "poe", "cámara ip", "camara ip", "cámaras ip", "camaras ip")):
        return "seguridad"

    # 4. Salud
    if any(k in n for k in ("tensiómetro", "tensiometro", "doppler", "nebulizador", "clínico", "clinico", "audífono", "audifono")):
        return "salud"

    # 5. Hogar y Cocina
    if any(k in n for k in ("balanza", "licuadora", "dispenser", "sacacorchos", "batidora", "horno", "cocina", "220v", "despertador")):
        return "hogar-cocina"

    # 6. Armas y Accesorios (rifles, pistolas, PCP, Nitro Pistón, CO2, calibres, miras, defensa)
    if any(
        k in n
        for k in (
            "rifle",
            "pistola",
            "pistolera",
            "nitro",
            "piston",
            "pistón",
            "pcp",
            "co2",
            "aire comprimido",
            "aires comprimidos",
            "5,5mm",
            "5.5mm",
            "4,5mm",
            "4.5mm",
            "6,35mm",
            "6.35mm",
            "calibre",
            "fox ",
            "bersa",
            "umarex",
            "krico",
            "asg ",
            "apolo",
            "b3-3p",
            "carabina",
            "escopeta",
            "resortera",
            "mira ",
            "red dot",
            "balin",
            "balín",
            "posta",
            "garraf",
            "inflador",
            "hidrogel",
            "pimienta",
            "defensa personal",
            "antirrobo",
            "camuflaje",
            "correas tacticas",
            "correa tactica",
            "mascara de airsoft",
            "airsoft",
            "aceite siliconado",
            "kit defensa",
            "kit fox",
            "cargadores de repuesto",
            "böro",
            "boro",
        )
    ):
        return "armas-accesorios"

    # 7. Camping y Pesca
    if any(
        k in n
        for k in (
            "caña",
            "reel",
            "pesca",
            "camping",
            "carpa",
            "fishing",
            "spinit",
            "shimano",
            "dawahujing",
            "piedra de afilar",
            "afilador",
            "chaira",
            "12v",
            "cuchillo",
            "navaja",
            "mosqueton",
            "mosquetón",
            "linterna",
            "encendedor",
            "bencina",
            "butano",
            "soplete",
            "anafe",
        )
    ):
        return "camping-pesca"

    # 8. Fotografía
    if any(
        k in n
        for k in (
            "revelado",
            "trípode",
            "tripode",
            "selfie",
            "luz led",
            "mini luz",
            "filtro",
            "disparador",
            "yongnuo",
            "nikon",
            "canon",
            "en-el",
            "cb-2lfe",
            "i68+",
            "lente",
            "cuadros",
            "banner",
            "gigantografia",
            "promo fotos",
            "con luz y micrófono",
            "fotolibro",
            "álbum",
            "album",
        )
    ):
        return "fotografia"

    # 9. Soportes para Celular (auto, moto, bici, magnéticos, ventosa, muñequeras)
    if any(
        k in n
        for k in (
            "soporte",
            "porta celular",
            "bracket",
            "car phone",
            "silicona holder",
            "separable 360",
            "muñequera",
            "manubrio",
        )
    ) and "laptop" not in n and "notebook" not in n:
        return "soportes"

    # 10. Tecnología y Handys (Baofeng, laptop stand, electrónica general)
    return "tecnologia"


class Command(BaseCommand):
    help = "Reorganiza las 10 categorías en su orden exacto, reasigna productos y carga descripciones."

    def handle(self, *args, **options):
        json_path = Path(settings.BASE_DIR) / "catalogo" / "data" / "descripciones_catalogo.json"
        if not json_path.exists():
            raise CommandError(f"No se encontró el archivo de descripciones: {json_path}")

        descripciones_map = json.loads(json_path.read_text(encoding="utf-8"))

        movidos = []
        renombrados = []
        actualizados_desc = 0

        with transaction.atomic():
            # 0. Sanear campos numéricos corruptos/vacíos en BD (ej. strings vacíos o NULL heredados en SQLite)
            tabla_prod = Producto._meta.db_table
            campos_saneo = [
                ("vistas", 0),
                ("agregados_carrito", 0),
                ("stock", 0),
                ("orden", 0),
                ("peso_gramos", 500),
                ("alto_cm", 15),
                ("ancho_cm", 15),
                ("largo_cm", 15),
            ]
            saneados_total = 0
            with connection.cursor() as cursor:
                for col, default_val in campos_saneo:
                    cursor.execute(
                        f"UPDATE {tabla_prod} SET {col} = %s WHERE {col} IS NULL OR TRIM(CAST({col} AS TEXT)) = ''",
                        [default_val],
                    )
                    if cursor.rowcount and cursor.rowcount > 0:
                        saneados_total += cursor.rowcount
            if saneados_total:
                self.stdout.write(f"Campos numéricos vacíos/nulos saneados en productos: {saneados_total}")

            # 1. Asegurar las 10 categorías objetivo con sus nombres y orden exacto (1 al 10)
            cats = {}
            for slug, nombre, orden in CATEGORIAS_OBJETIVO:
                cat_obj, _ = Categoria.objects.get_or_create(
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

            # 2. Renombrar productos sensibles para pasarelas de pago y auditar categoría + descripción
            for prod in Producto.objects.select_related("categoria").order_by("id"):
                fields_to_update = []

                nombre_clave = " ".join((prod.nombre or "").strip().lower().split())
                nuevo_nombre = RENOMBRES_SEGUROS.get(nombre_clave)
                if not nuevo_nombre and "picana" in nombre_clave:
                    limpio = re.sub(r"(?i)\b(?:linterna\s*/\s*)?picana(?:\s+el[eé]ctrica)?\b", "", prod.nombre).strip(" -/")
                    nuevo_nombre = (
                        f"Linterna para Defensa Personal Antirrobo {limpio}".strip()
                        if limpio
                        else "Linterna para Defensa Personal Antirrobo"
                    )

                if nuevo_nombre and prod.nombre != nuevo_nombre:
                    renombrados.append((prod.nombre, nuevo_nombre))
                    prod.nombre = nuevo_nombre
                    prod.slug = generar_slug_unico(prod, nuevo_nombre)
                    fields_to_update.extend(["nombre", "slug"])
                elif "picana" in (prod.slug or "").lower():
                    prod.slug = generar_slug_unico(prod, prod.nombre)
                    fields_to_update.append("slug")

                info = descripciones_map.get(prod.nombre)
                if info:
                    nuevo_slug = info["categoria"]
                    nueva_desc = info["descripcion"]
                else:
                    nuevo_slug = _clasificar_por_nombre(prod.nombre)
                    nueva_desc = prod.descripcion
                    if nueva_desc and "picana" in nueva_desc.lower():
                        nueva_desc = re.sub(
                            r"(?i)\b(?:linterna\s*/\s*)?picana(?:\s+el[eé]ctrica)?\b",
                            "linterna para defensa personal antirrobo",
                            nueva_desc,
                        )

                nueva_cat = cats.get(nuevo_slug, cats["tecnologia"])
                if prod.categoria_id != nueva_cat.id:
                    viejo_slug = prod.categoria.slug if prod.categoria else "sin-categoria"
                    movidos.append((prod.nombre, viejo_slug, nueva_cat.slug))
                    prod.categoria = nueva_cat
                    fields_to_update.append("categoria")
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

        # 4. Resumen detallado
        self.stdout.write(
            self.style.SUCCESS(
                f"Reorganización completa -> Renombrados: {len(renombrados)} | "
                f"Categorías reasignadas: {len(movidos)} | "
                f"Descripciones actualizadas: {actualizados_desc}"
            )
        )
        if renombrados:
            self.stdout.write("Productos renombrados:")
            for viejo_n, nuevo_n in renombrados:
                self.stdout.write(f"  * {viejo_n} -> {nuevo_n}")
        if movidos:
            self.stdout.write("Productos movidos:")
            for nombre_p, viejo, nuevo in movidos:
                self.stdout.write(f"  * {nombre_p}: {viejo} -> {nuevo}")

        resumen = (
            Categoria.objects.filter(activa=True)
            .annotate(total=Count("productos"))
            .order_by("orden", "nombre")
        )
        self.stdout.write("Orden final de categorías:")
        for c in resumen:
            self.stdout.write(f"  {c.orden:2d}. {c.nombre} ({c.slug}): {c.total} productos")
