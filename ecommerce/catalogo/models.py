"""
Modelos del catálogo: Categoria, Producto e ImagenProducto.

Notas de diseño:
- `precio` es opcional: si está vacío el producto se muestra como
  "Consultar" (igual que en el catálogo estático actual) y no se puede
  comprar online.
- `Producto.to_mp_item()` deja lista la conversión al formato de ítem que
  pide la API de Mercado Pago (Checkout Pro).
"""
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify



def generar_slug_unico(instancia, texto, campo="slug"):
    """Genera un slug único para el modelo de `instancia` a partir de `texto`."""
    modelo = instancia.__class__
    max_len = modelo._meta.get_field(campo).max_length
    base = (slugify(texto) or "item")[:max_len]
    slug = base
    n = 2
    while modelo.objects.filter(**{campo: slug}).exclude(pk=instancia.pk).exists():
        sufijo = f"-{n}"
        slug = f"{base[: max_len - len(sufijo)]}{sufijo}"
        n += 1
    return slug


class Categoria(models.Model):
    nombre = models.CharField("nombre", max_length=100, unique=True)
    slug = models.SlugField(
        "identificador URL",
        max_length=120,
        unique=True,
        blank=True,
        help_text="Se completa solo a partir del nombre.",
    )
    orden = models.PositiveSmallIntegerField(
        "orden", default=0, help_text="Orden en la barra de filtros (menor = primero)."
    )
    activa = models.BooleanField("activa", default=True)

    class Meta:
        verbose_name = "categoría"
        verbose_name_plural = "categorías"
        ordering = ["orden", "nombre"]

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = generar_slug_unico(self, self.nombre)
        super().save(*args, **kwargs)


class Producto(models.Model):
    # --- Datos básicos ---
    nombre = models.CharField("nombre", max_length=200)
    slug = models.SlugField(
        "identificador URL",
        max_length=220,
        unique=True,
        blank=True,
        help_text="Se completa solo a partir del nombre.",
    )
    sku = models.CharField(
        "código interno (SKU)",
        max_length=50,
        unique=True,
        blank=True,
        null=True,
        help_text="Opcional. Código propio del local.",
    )
    descripcion = models.TextField("descripción", blank=True)
    categoria = models.ForeignKey(
        Categoria,
        verbose_name="categoría",
        on_delete=models.PROTECT,
        related_name="productos",
    )

    # --- Precio ---
    precio = models.DecimalField(
        "precio (ARS)",
        max_digits=12,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text='Dejar vacío para mostrar "Consultar".',
    )
    precio_oferta = models.DecimalField(
        "precio de oferta (ARS)",
        max_digits=12,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Opcional. Debe ser menor al precio normal.",
    )

    # --- Imagen y stock ---
    imagen = models.ImageField(
        "imagen principal", upload_to="productos/", blank=True
    )
    stock = models.PositiveIntegerField("stock", default=0)

    # --- Dimensiones y peso (Logística / Correo Argentino MiCorreo) ---
    peso_gramos = models.PositiveIntegerField(
        "peso (gramos)",
        default=500,
        validators=[MinValueValidator(1)],
        help_text="Peso unitario del producto en gramos (entre 1 y 50000 g).",
    )
    alto_cm = models.PositiveIntegerField(
        "alto (cm)",
        default=15,
        validators=[MinValueValidator(1)],
        help_text="Alto del paquete en centímetros.",
    )
    ancho_cm = models.PositiveIntegerField(
        "ancho (cm)",
        default=15,
        validators=[MinValueValidator(1)],
        help_text="Ancho del paquete en centímetros.",
    )
    largo_cm = models.PositiveIntegerField(
        "largo (cm)",
        default=15,
        validators=[MinValueValidator(1)],
        help_text="Largo del paquete en centímetros.",
    )

    # --- Visibilidad / promociones ---
    activo = models.BooleanField(
        "visible en la tienda",
        default=True,
        help_text="Desmarcar para ocultarlo sin borrarlo.",
    )
    destacado = models.BooleanField(
        default=False,
        verbose_name="Destacado",
        help_text='Aparece primero en el catálogo y en el carrusel de "Ofertas Especiales".',
    )
    etiqueta_promo = models.CharField(
        "etiqueta de promoción",
        max_length=40,
        blank=True,
        help_text='Ej: "OFERTA DESTACADA", "COMBO TECH".',
    )
    orden = models.PositiveIntegerField(
        "orden",
        default=0,
        db_index=True,
        help_text="Posición en el catálogo y carruseles (menor = primero).",
    )
    requiere_fotos = models.BooleanField(
        "requiere fotos",
        default=False,
        help_text="Marcar si el producto necesita que el cliente envíe sus fotos para personalizarlo (ej. packs de fotos, fotolibros).",
    )

    # --- Métricas de interacción y popularidad ---
    vistas = models.PositiveBigIntegerField(
        "visualizaciones",
        default=0,
        help_text="Cantidad de veces que los usuarios vieron el detalle o buscaron este producto.",
    )
    agregados_carrito = models.PositiveBigIntegerField(
        "intenciones de compra (carrito)",
        default=0,
        help_text="Cantidad de veces que este producto fue agregado a un carrito de compras.",
    )

    # --- Auditoría ---
    creado = models.DateTimeField("creado", auto_now_add=True)
    actualizado = models.DateTimeField("actualizado", auto_now=True)

    class Meta:
        verbose_name = "producto"
        verbose_name_plural = "productos"
        ordering = ["orden", "-id"]
        indexes = [
            models.Index(fields=["activo", "categoria"]),
            models.Index(fields=["-destacado", "-id"]),
            models.Index(fields=["orden", "-id"]),
        ]


    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = generar_slug_unico(self, self.nombre)
        if self.sku == "":
            self.sku = None  # Evita choques de unicidad con SKU vacíos.
        if self._state.adding and self.orden == 0:
            max_orden = Producto.objects.aggregate(m=models.Max("orden"))["m"] or 0
            self.orden = max_orden + 1
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()

        def _parse_int_field(field_name, label):
            val = getattr(self, field_name)
            if val is None or (isinstance(val, str) and val.strip() == ""):
                return None
            if isinstance(val, bool) or not isinstance(val, int):
                try:
                    val = int(str(val).strip())
                except (TypeError, ValueError):
                    raise ValidationError({field_name: f"El campo {label} debe ser un número entero válido."})
                setattr(self, field_name, val)
            return val

        def _parse_decimal_field(field_name, label):
            val = getattr(self, field_name)
            if val is None or val == "":
                return None
            if not isinstance(val, Decimal):
                try:
                    val = Decimal(str(val).strip().replace(",", "."))
                except Exception:
                    raise ValidationError({field_name: f"El campo {label} debe ser un número válido."})
                setattr(self, field_name, val)
            return val

        precio = _parse_decimal_field("precio", "precio")
        precio_oferta = _parse_decimal_field("precio_oferta", "precio de oferta")

        if precio_oferta is not None:
            if precio is None:
                raise ValidationError(
                    {"precio_oferta": "Para cargar una oferta primero definí el precio normal."}
                )
            if precio_oferta >= precio:
                raise ValidationError(
                    {"precio_oferta": "El precio de oferta debe ser menor al precio normal."}
                )

        peso_gramos = _parse_int_field("peso_gramos", "peso (gramos)")
        alto_cm = _parse_int_field("alto_cm", "alto (cm)")
        ancho_cm = _parse_int_field("ancho_cm", "ancho (cm)")
        largo_cm = _parse_int_field("largo_cm", "largo (cm)")

        if peso_gramos is not None and (peso_gramos < 1 or peso_gramos > 50000):
            raise ValidationError(
                {"peso_gramos": "El peso debe estar entre 1 y 50000 gramos según los límites de MiCorreo."}
            )
        if (
            alto_cm is not None
            and ancho_cm is not None
            and largo_cm is not None
            and (alto_cm + ancho_cm + largo_cm) > 300
        ):
            raise ValidationError(
                "La suma de alto, ancho y largo no puede superar los 300 cm según los límites de MiCorreo."
            )

    # ------------------------------------------------------------------
    # Lógica de negocio
    # ------------------------------------------------------------------
    @property
    def precio_a_consultar(self):
        return self.precio is None

    @property
    def en_oferta(self):
        return self.precio is not None and self.precio_oferta is not None

    @property
    def precio_final(self):
        """Precio vigente del producto (oferta si existe). Equivale al precio Efectivo / Transferencia. None si es 'Consultar'."""
        if self.en_oferta:
            return self.precio_oferta
        return self.precio

    @property
    def precio_efectivo_transferencia(self):
        """Precio especial para pago en Efectivo o Transferencia bancaria. None si es 'Consultar'."""
        return self.precio_final

    @property
    def precio_lista_mp(self):
        """Precio de lista para Mercado Pago / GOcuotas (+10% sobre el precio vigente, redondeado a entero sin centavos)."""
        base = self.precio_efectivo_transferencia
        if base is None:
            return None
        return (base * Decimal("1.10")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    @property
    def hay_stock(self):
        return self.stock > 0

    @property
    def stock_bajo(self):
        return self.stock <= getattr(settings, "STOCK_BAJO_UMBRAL", 2)

    @property
    def se_puede_comprar(self):
        """True si puede venderse online (si no, se mantiene la consulta por WhatsApp)."""
        return self.activo and self.precio_final is not None and self.hay_stock

    # ------------------------------------------------------------------
    # Galería de imágenes
    # ------------------------------------------------------------------
    @property
    def fotos(self):
        """
        Retorna la lista de URLs de todas las fotos disponibles del producto:
        la imagen principal (si existe) seguida de las imágenes adicionales.
        """
        lista = []
        if self.imagen:
            try:
                lista.append(self.imagen.url)
            except Exception:
                pass
        for img_extra in self.imagenes.all():
            if img_extra.imagen:
                try:
                    url = img_extra.imagen.url
                    if url not in lista:
                        lista.append(url)
                except Exception:
                    pass
        return lista

    @property
    def tiene_multiples_fotos(self):
        """Devuelve True si el producto tiene más de una foto."""
        return len(self.fotos) > 1

    @property
    def imagen_url(self):
        """Devuelve la URL de la primera foto disponible o cadena vacía."""
        todas = self.fotos
        return todas[0] if todas else ""

    # ------------------------------------------------------------------
    # Integración Mercado Pago
    # ------------------------------------------------------------------
    def to_mp_item(self, cantidad=1, request=None):
        """
        Devuelve el ítem en el formato que espera la API de preferencias de
        Mercado Pago. `request` se usa para armar la URL absoluta de la foto.
        """
        if not self.se_puede_comprar:
            raise ValueError(f'El producto "{self}" no está disponible para la venta online.')
        if cantidad < 1 or cantidad > self.stock:
            raise ValueError(f'Cantidad inválida para "{self}" (stock: {self.stock}).')

        item = {
            "id": self.sku or str(self.pk),
            "title": self.nombre[:256],
            "description": (self.descripcion or self.nombre)[:256],
            "category_id": self.categoria.slug,
            "quantity": int(cantidad),
            "unit_price": float(self.precio_final),
            "currency_id": getattr(settings, "MONEDA", "ARS"),
        }
        if self.imagen_url and request is not None:
            item["picture_url"] = request.build_absolute_uri(self.imagen_url)
        return item



class ImagenProducto(models.Model):
    """Fotos adicionales de un producto (galería)."""

    producto = models.ForeignKey(
        Producto,
        verbose_name="producto",
        on_delete=models.CASCADE,
        related_name="imagenes",
    )
    imagen = models.ImageField("imagen", upload_to="productos/galeria/")
    orden = models.PositiveSmallIntegerField("orden", default=0)

    class Meta:
        verbose_name = "imagen adicional"
        verbose_name_plural = "imágenes adicionales"
        ordering = ["orden", "id"]

    def __str__(self):
        return f"Imagen de {self.producto}"


class SiteStatistics(models.Model):
    """
    Modelo Singleton para estadísticas globales del sitio y catálogo.
    Mantiene un contador persistente del total acumulado de visitas.
    """

    total_visitas = models.PositiveBigIntegerField(
        "total de visitas",
        default=0,
        help_text="Contador global acumulado de visitas a la tienda.",
    )
    ultima_visita = models.DateTimeField(
        "última visita",
        auto_now=True,
        help_text="Fecha y hora de la última visita registrada.",
    )

    class Meta:
        verbose_name = "estadística del sitio"
        verbose_name_plural = "estadísticas del sitio"

    def __str__(self):
        return f"Estadísticas del Sitio ({self.total_visitas} visitas)"

    def save(self, *args, **kwargs):
        # Patrón Singleton: fuerza siempre la clave primaria a 1
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Protege el registro único para evitar pérdida de métricas
        pass

    @classmethod
    def obtener(cls):
        """Obtiene o crea la instancia única de estadísticas (Singleton)."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def incrementar(cls):
        """
        Incrementa de forma atómica y concurrente (+1) el contador de visitas.
        Usa F() expressions para evitar condiciones de carrera (race conditions).
        """
        cls.objects.get_or_create(pk=1)
        cls.objects.filter(pk=1).update(
            total_visitas=models.F("total_visitas") + 1,
            ultima_visita=timezone.now(),
        )


class VisitanteRecurrente(models.Model):
    """
    Registra la frecuencia de visitas de usuarios y clientes (autenticados o por sesión)
    para identificar usuarios repetidos / recurrentes en el panel de estadísticas.
    """

    identificador = models.CharField("identificador de sesión / cliente", max_length=120, unique=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="usuario registrado",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="visitas_recurrentes",
    )
    ip_address = models.GenericIPAddressField("dirección IP", null=True, blank=True)
    total_visitas = models.PositiveIntegerField("cantidad de ingresos", default=1)
    tiene_carrito_activo = models.BooleanField("con productos en carrito", default=False)
    items_en_carrito = models.PositiveIntegerField("unidades en carrito", default=0)
    primera_visita = models.DateTimeField("primer ingreso", auto_now_add=True)
    ultima_visita = models.DateTimeField("último ingreso", auto_now=True)

    class Meta:
        verbose_name = "visitante / usuario recurrente"
        verbose_name_plural = "visitantes y usuarios recurrentes"
        ordering = ["-total_visitas", "-ultima_visita"]

    def __str__(self):
        if self.usuario:
            nombre = f"{self.usuario.first_name} {self.usuario.last_name}".strip() or self.usuario.username
            return f"{nombre} ({self.usuario.email}) — {self.total_visitas} visitas"
        return f"Visitante #{self.identificador[:10]} — {self.total_visitas} visitas"


