from django.urls import path
from pedidos import views as pedidos_views
from . import views

urlpatterns = [
    path("", views.index, name="inicio"),
    path("index.html", views.index, name="inicio_html"),
    path("catalogo/", views.catalogo, name="catalogo"),
    path("catalogo.html", views.catalogo, name="catalogo_html"),
    path("carrito/", views.carrito, name="carrito"),
    path("carrito.html", views.carrito, name="carrito_html"),
    path("api/cotizar-envio/", views.api_cotizar_envio, name="api_cotizar_envio"),
    path("api/sucursales-correo/", views.api_sucursales_correo, name="api_sucursales_correo"),
    path("api/producto/<int:producto_id>/vista/", views.api_registrar_vista_producto, name="api_registrar_vista_producto"),
    path("checkout/", views.checkout, name="checkout"),
    path("pago/exitoso/", views.pago_exitoso, name="pago_exitoso"),
    path("pago/gocuotas/exitoso/", pedidos_views.gocuotas_retorno_exitoso, name="gocuotas_retorno_exitoso"),
    path("pago/gocuotas/fallido/", pedidos_views.gocuotas_retorno_fallido, name="gocuotas_retorno_fallido"),
    path("webhooks/mercadopago/", views.webhook_mercadopago, name="webhook_mercadopago"),
    path("webhooks/gocuotas/", pedidos_views.webhook_gocuotas, name="webhook_gocuotas"),
    # Autenticación y perfil de usuario
    path("registro/", views.registro_view, name="registro"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("perfil/", views.perfil_view, name="perfil"),
    # Technical SEO y Crawlers
    path("robots.txt", views.robots_txt, name="robots_txt"),
    path("sitemap.xml", views.sitemap_xml, name="sitemap_xml"),
    path("llms.txt", views.llms_txt, name="llms_txt"),
]

