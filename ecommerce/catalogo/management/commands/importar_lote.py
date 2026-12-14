"""
Management command para importar/actualizar un lote de productos desde
`carga_productos/preview.json`, convirtiendo `.HEIC` a `.JPG` optimizado si es
necesario y asociando tanto la imagen principal (`Producto.imagen`) como la
galería secundaria (`ImagenProducto`).
"""
import json
import shutil
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from PIL import Image, ImageOps

from catalogo.models import Categoria, ImagenProducto, Producto


def _asegurar_heif():
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        return True
    except ImportError:
        return False


class Command(BaseCommand):
    help = "Importa o actualiza productos e imágenes de galería desde carga_productos/preview.json"

    def add_arguments(self, parser):
        parser.add_argument(
            "--json",
            dest="json_path",
            default=None,
            help="Ruta a preview.json (por defecto: ../carga_productos/preview.json).",
        )
        parser.add_argument(
            "--fotos-jpg",
            dest="fotos_jpg_dir",
            default=None,
            help="Carpeta con fotos .jpg preconvertidas (por defecto: ../carga_productos/fotos_jpg).",
        )
        parser.add_argument(
            "--fotos-raw",
            dest="fotos_raw_dir",
            default=None,
            help="Carpeta con fotos originales .HEIC/.JPG (por defecto: ../carga_productos/fotos).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simula la importación sin modificar la base de datos ni copiar archivos.",
        )

    def _resolver_imagen(self, jpg_name, heic_name, jpg_dir, raw_dir, destino_dir, dry_run=False):
        """
        Obtiene o convierte la imagen a JPG optimizado en `destino_dir / jpg_name`.
        Prioriza el `.jpg` ya convertido en `jpg_dir`; si no existe, convierte desde `raw_dir`.
        """
        if not jpg_name and not heic_name:
            return ""

        target_name = jpg_name or (Path(heic_name).stem + ".jpg")
        src_jpg = (jpg_dir / target_name) if jpg_dir else None
        src_raw = None
        if raw_dir:
            if heic_name and (raw_dir / heic_name).exists():
                src_raw = raw_dir / heic_name
            elif (raw_dir / target_name).exists():
                src_raw = raw_dir / target_name
            else:
                stem = Path(target_name).stem
                for cand in raw_dir.glob(f"{stem}.*"):
                    src_raw = cand
                    break

        if (not src_jpg or not src_jpg.exists()) and (not src_raw or not src_raw.exists()):
            raise CommandError(
                f"No se encontró la imagen '{target_name}' (ni '{heic_name}') en {jpg_dir} ni en {raw_dir}."
            )

        if dry_run:
            return target_name

        destino_dir.mkdir(parents=True, exist_ok=True)
        dest_path = destino_dir / target_name

        if src_jpg and src_jpg.exists():
            shutil.copy2(src_jpg, dest_path)
        else:
            if src_raw.suffix.lower() in (".heic", ".heif"):
                if not _asegurar_heif():
                    raise CommandError(
                        f"Se requiere 'pillow-heif' para convertir {src_raw.name}, o subir la carpeta fotos_jpg/."
                    )
            with Image.open(src_raw) as im:
                im_fixed = ImageOps.exif_transpose(im).convert("RGB")
                max_side = 1400
                if max(im_fixed.size) > max_side:
                    scale = max_side / max(im_fixed.size)
                    new_size = (int(im_fixed.width * scale), int(im_fixed.height * scale))
                    im_fixed = im_fixed.resize(new_size, Image.Resampling.LANCZOS)
                im_fixed.save(dest_path, "JPEG", quality=85, optimize=True)

        return target_name

    def handle(self, *args, **options):
        repo_root = settings.BASE_DIR.parent
        base_carga = repo_root / "carga_productos"
        if not base_carga.exists() and (settings.BASE_DIR / "carga_productos").exists():
            base_carga = settings.BASE_DIR / "carga_productos"

        json_path = Path(options["json_path"]) if options["json_path"] else (base_carga / "preview.json")
        jpg_dir = Path(options["fotos_jpg_dir"]) if options["fotos_jpg_dir"] else (base_carga / "fotos_jpg")
        raw_dir = Path(options["fotos_raw_dir"]) if options["fotos_raw_dir"] else (base_carga / "fotos")
        dry_run = options["dry_run"]

        if not json_path.exists():
            raise CommandError(f"No existe el archivo JSON de lote: {json_path}")

        items = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            raise CommandError("El archivo preview.json debe contener una lista de productos.")

        destino_principal = Path(settings.MEDIA_ROOT) / "productos"
        destino_galeria = destino_principal / "galeria"

        cats_defaults = {
            "fotografia": ("Fotografía", 1),
            "soportes": ("Soportes para Celular", 2),
            "armas-accesorios": ("Armas y Accesorios", 3),
            "camping-pesca": ("Camping y Pesca", 4),
            "calculadoras": ("Calculadoras", 5),
            "tecnologia": ("Tecnología y Handys", 6),
            "teclados-mouse": ("Teclados y Mouse", 7),
            "hogar-cocina": ("Hogar y Cocina", 8),
            "salud": ("Salud", 9),
            "seguridad": ("Seguridad", 10),
        }
        categorias_cache = {}
        for slug, (nombre_cat, orden_cat) in cats_defaults.items():
            cat_obj = Categoria.objects.filter(slug=slug).first()
            if not cat_obj and not dry_run:
                cat_obj = Categoria.objects.create(slug=slug, nombre=nombre_cat, orden=orden_cat, activa=True)
            categorias_cache[slug] = cat_obj

        creados = 0
        actualizados = 0
        omitidos = 0
        fotos_galeria_total = 0

        context_mgr = transaction.atomic() if not dry_run else _nullcontext()
        with context_mgr:
            for entry in items:
                if not entry.get("incluir", True):
                    omitidos += 1
                    continue

                nombre = (entry.get("nombre") or "").strip()
                if not nombre:
                    omitidos += 1
                    continue

                cat_slug = (entry.get("categoria_slug") or "varios").strip()
                categoria = categorias_cache.get(cat_slug) or categorias_cache.get("varios")
                if not categoria and not dry_run:
                    categoria = Categoria.objects.first()

                precio_val = entry.get("precio")
                precio = Decimal(str(precio_val)) if precio_val not in (None, "", 0, "0") else None
                stock = int(entry.get("stock", 1))
                descripcion = (entry.get("descripcion") or "").strip()

                foto_p = entry.get("foto_principal")
                heic_p = entry.get("heic_principal")
                nombre_archivo_p = self._resolver_imagen(
                    foto_p, heic_p, jpg_dir, raw_dir, destino_principal, dry_run=dry_run
                )
                rel_principal = f"productos/{nombre_archivo_p}" if nombre_archivo_p else ""

                # Buscar existente por imagen principal del lote o por nombre exacto (evita duplicar)
                existente = None
                if rel_principal:
                    existente = Producto.objects.filter(imagen=rel_principal).first()
                if existente is None:
                    existente = Producto.objects.filter(nombre__iexact=nombre).first()

                if dry_run:
                    if existente:
                        actualizados += 1
                    else:
                        creados += 1
                else:
                    if existente:
                        existente.nombre = nombre
                        existente.categoria = categoria
                        existente.precio = precio
                        existente.stock = stock
                        existente.descripcion = descripcion
                        existente.activo = True
                        if rel_principal:
                            existente.imagen = rel_principal
                        existente.save()
                        prod = existente
                        actualizados += 1
                    else:
                        prod = Producto.objects.create(
                            nombre=nombre,
                            categoria=categoria,
                            precio=precio,
                            stock=stock,
                            descripcion=descripcion,
                            imagen=rel_principal,
                            activo=True,
                        )
                        creados += 1

                # Procesar fotos secundarias (galería)
                sec_jpgs = entry.get("fotos_secundarias") or []
                sec_heics = entry.get("heic_secundarias") or []
                rels_galeria = []
                for idx_sec, s_jpg in enumerate(sec_jpgs, start=1):
                    s_heic = sec_heics[idx_sec - 1] if idx_sec - 1 < len(sec_heics) else None
                    saved_sec = self._resolver_imagen(
                        s_jpg, s_heic, jpg_dir, raw_dir, destino_galeria, dry_run=dry_run
                    )
                    if saved_sec:
                        rel_sec = f"productos/galeria/{saved_sec}"
                        rels_galeria.append((idx_sec, rel_sec))
                        fotos_galeria_total += 1

                if not dry_run and rels_galeria:
                    # Sincronizar galería sin duplicar
                    existentes_sec = set(prod.imagenes.values_list("imagen", flat=True))
                    for orden_sec, rel_sec in rels_galeria:
                        if rel_sec not in existentes_sec:
                            ImagenProducto.objects.create(
                                producto=prod,
                                imagen=rel_sec,
                                orden=orden_sec,
                            )

        modo_txt = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{modo_txt}Importación finalizada -> Creados: {creados} | "
                f"Actualizados: {actualizados} | Omitidos: {omitidos} | "
                f"Fotos secundarias (galería): {fotos_galeria_total}"
            )
        )


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
