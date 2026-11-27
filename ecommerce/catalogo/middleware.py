"""
Middleware personalizado para registrar visitas en el contador global del sitio
y actualizar métricas de usuarios repetidos e intención de compra en carritos.
"""
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from .models import SiteStatistics, VisitanteRecurrente


class ContadorVisitasMiddleware:
    """
    Middleware que incrementa +1 en SiteStatistics cada vez que un usuario
    carga la página principal o la página del catálogo, y registra/actualiza
    la frecuencia de visita del usuario (VisitanteRecurrente) y su carrito activo.
    Ignora deliberadamente peticiones a /panel/, /admin/, estáticos y multimedia.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        # Solo contar peticiones GET exitosas (200 OK)
        if request.method == "GET" and response.status_code == 200:
            path = request.path

            # Ignorar /admin/, /panel/, estáticos, multimedia y favicon
            if not self._es_ruta_ignorada(path):
                if self._es_ruta_catalogo(path):
                    try:
                        SiteStatistics.incrementar()
                        self._registrar_visitante(request)
                    except Exception:
                        pass
                elif path.startswith("/carrito"):
                    try:
                        self._registrar_visitante(request, incrementar_visita=False)
                    except Exception:
                        pass

        return response

    def _registrar_visitante(self, request, incrementar_visita=True):
        usuario = request.user if getattr(request, "user", None) and request.user.is_authenticated else None

        if usuario:
            identificador = f"user_{usuario.pk}"
        else:
            if hasattr(request, "session"):
                if not request.session.session_key:
                    request.session.save()
                identificador = f"sess_{request.session.session_key}"
            else:
                return

        carrito = request.session.get("carrito", {}) if hasattr(request, "session") else {}
        unidades = 0
        if isinstance(carrito, dict):
            unidades = sum(
                c if isinstance(c, int) else c.get("cantidad", 1)
                for c in carrito.values()
                if isinstance(c, (int, dict))
            )

        ip_addr = (
            request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
            or request.META.get("REMOTE_ADDR")
            or None
        )

        visitante, creado = VisitanteRecurrente.objects.get_or_create(
            identificador=identificador,
            defaults={
                "usuario": usuario,
                "ip_address": ip_addr,
                "total_visitas": 1,
                "tiene_carrito_activo": unidades > 0,
                "items_en_carrito": unidades,
            },
        )
        if not creado:
            campos_update = {
                "tiene_carrito_activo": unidades > 0,
                "items_en_carrito": unidades,
                "ultima_visita": timezone.now(),
            }
            if usuario and not visitante.usuario_id:
                campos_update["usuario"] = usuario
            if ip_addr:
                campos_update["ip_address"] = ip_addr
            if incrementar_visita:
                campos_update["total_visitas"] = F("total_visitas") + 1
            VisitanteRecurrente.objects.filter(pk=visitante.pk).update(**campos_update)

    def _es_ruta_ignorada(self, path):
        if path.startswith("/admin/") or path.startswith("/panel/"):
            return True
        static_url = getattr(settings, "STATIC_URL", "/static/")
        if static_url and path.startswith(static_url):
            return True
        media_url = getattr(settings, "MEDIA_URL", "/media/")
        if media_url and path.startswith(media_url):
            return True
        if path == "/favicon.ico":
            return True
        return False

    def _es_ruta_catalogo(self, path):
        # Página principal (index) y catálogo general
        return path in {"/", "/index.html", "/catalogo/", "/catalogo.html"} or path.startswith("/catalogo")
