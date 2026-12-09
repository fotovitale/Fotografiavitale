from django.urls import path
from . import views

urlpatterns = [
    path("", views.index, name="inicio"),
    path("index.html", views.index, name="inicio_html"),
    path("catalogo/", views.catalogo, name="catalogo"),
    path("catalogo.html", views.catalogo, name="catalogo_html"),
    # Modo Edición en Contexto
    path("edicion/login/", views.edicion_login, name="edicion_login"),
    path("edicion/toggle/", views.edicion_toggle, name="edicion_toggle"),
    path("edicion/productos/crear/", views.edicion_producto_crear, name="edicion_producto_crear"),
    path("edicion/productos/<int:pk>/editar/", views.edicion_producto_editar, name="edicion_producto_editar"),
    path("edicion/productos/<int:pk>/estado/", views.edicion_producto_estado, name="edicion_producto_estado"),
    path("edicion/productos/<int:pk>/eliminar/", views.edicion_producto_eliminar, name="edicion_producto_eliminar"),
    path("edicion/productos/reordenar/", views.edicion_productos_reordenar, name="edicion_productos_reordenar"),
    path("edicion/metricas/", views.edicion_metricas, name="edicion_metricas"),
]
