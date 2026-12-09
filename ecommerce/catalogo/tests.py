from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .models import Categoria, Producto, SiteStatistics



class ProductoModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.cat = Categoria.objects.get(slug="tecnologia")  # precargada por migración

    def crear(self, **kw):
        datos = {"nombre": "Joystick PS4", "categoria": self.cat}
        datos.update(kw)
        return Producto.objects.create(**datos)

    def test_categorias_precargadas(self):
        slugs = set(Categoria.objects.values_list("slug", flat=True))
        self.assertTrue({"fotografia", "tecnologia", "outdoor", "varios"} <= slugs)

    def test_slug_automatico_y_unico(self):
        p1 = self.crear()
        p2 = self.crear()
        self.assertEqual(p1.slug, "joystick-ps4")
        self.assertEqual(p2.slug, "joystick-ps4-2")

    def test_sin_precio_es_a_consultar_y_no_se_compra(self):
        p = self.crear(stock=5)
        self.assertTrue(p.precio_a_consultar)
        self.assertIsNone(p.precio_final)
        self.assertFalse(p.se_puede_comprar)

    def test_precio_final_usa_oferta(self):
        p = self.crear(precio=Decimal("1000"), precio_oferta=Decimal("800"), stock=1)
        self.assertTrue(p.en_oferta)
        self.assertEqual(p.precio_final, Decimal("800"))
        self.assertTrue(p.se_puede_comprar)

    def test_sin_stock_no_se_compra(self):
        p = self.crear(precio=Decimal("1000"), stock=0)
        self.assertFalse(p.hay_stock)
        self.assertFalse(p.se_puede_comprar)

    def test_validacion_oferta(self):
        p = Producto(nombre="X", categoria=self.cat, precio=Decimal("100"), precio_oferta=Decimal("150"))
        with self.assertRaises(ValidationError):
            p.full_clean()
        p = Producto(nombre="X", categoria=self.cat, precio_oferta=Decimal("50"))
        with self.assertRaises(ValidationError):
            p.full_clean()

    def test_to_mp_item(self):
        p = self.crear(precio=Decimal("1500.50"), stock=3, sku="JOY-01")
        item = p.to_mp_item(cantidad=2)
        self.assertEqual(item["id"], "JOY-01")
        self.assertEqual(item["quantity"], 2)
        self.assertEqual(item["unit_price"], 1500.50)
        self.assertEqual(item["currency_id"], "ARS")

    def test_to_mp_item_rechaza_no_comprable_o_cantidad_invalida(self):
        with self.assertRaises(ValueError):
            self.crear().to_mp_item()
        p = self.crear(precio=Decimal("10"), stock=1)
        with self.assertRaises(ValueError):
            p.to_mp_item(cantidad=2)


class AdminPermisosTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser("duenio", "d@x.com", "clave-segura-123")
        cls.empleado = User.objects.create_user("empleado", password="clave-segura-123", is_staff=True)
        cls.empleado.groups.add(Group.objects.get(name="Empleados"))
        cls.producto = Producto.objects.create(
            nombre="Linterna", categoria=Categoria.objects.get(slug="outdoor")
        )

    def test_grupo_empleados_permisos(self):
        perms = set(
            Group.objects.get(name="Empleados").permissions.values_list("codename", flat=True)
        )
        self.assertIn("change_producto", perms)
        self.assertIn("add_producto", perms)
        self.assertNotIn("delete_producto", perms)
        self.assertNotIn("view_pedido", perms)

    def test_superusuario_ve_todas_las_pantallas(self):
        self.client.force_login(self.admin)
        for nombre in (
            "admin:catalogo_producto_changelist",
            "admin:catalogo_producto_add",
            "admin:catalogo_categoria_changelist",
            "admin:pedidos_pedido_changelist",
            "admin:pedidos_pago_changelist",
        ):
            with self.subTest(nombre=nombre):
                self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)
        url = reverse("admin:catalogo_producto_change", args=[self.producto.pk])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_empleado_edita_productos_pero_no_ve_pedidos(self):
        self.client.force_login(self.empleado)
        self.assertEqual(
            self.client.get(reverse("admin:catalogo_producto_changelist")).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("admin:pedidos_pedido_changelist")).status_code, 403
        )


class CatalogoViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.cat = Categoria.objects.get(slug="fotografia")
        cls.p1 = Producto.objects.create(
            nombre="Cámara Vintage",
            categoria=cls.cat,
            precio=Decimal("45000"),
            stock=3,
            activo=True,
            destacado=True,
            etiqueta_promo="OFERTA ESPECIAL",
        )
        cls.p2 = Producto.objects.create(
            nombre="Rollo 35mm",
            categoria=cls.cat,
            precio=None,
            stock=0,
            activo=True,
        )

    def test_pagina_inicio_renderiza_correctamente(self):
        resp = self.client.get(reverse("inicio"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "index.html")
        self.assertIn("promos", resp.context)
        self.assertIn("promos_json", resp.context)
        self.assertContains(resp, "Cámara Vintage")

    def test_pagina_catalogo_renderiza_correctamente(self):
        resp = self.client.get(reverse("catalogo"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "catalogo.html")
        self.assertIn("categorias", resp.context)
        self.assertIn("productos_json", resp.context)
        self.assertContains(resp, "Cámara Vintage")
        self.assertContains(resp, "Rollo 35mm")

    def test_ordenamiento_predeterminado_respeta_orden_y_nuevos_al_final(self):
        p_nuevo = Producto.objects.create(
            nombre="Trípode Nuevo",
            categoria=self.cat,
            activo=True,
            destacado=False,
        )
        resp = self.client.get(reverse("catalogo"))
        productos = list(resp.context["productos"])
        # Los productos nuevos deben ir al final sin pisar los primeros lugares
        self.assertEqual(productos[0], self.p1)
        self.assertEqual(productos[1], self.p2)
        self.assertEqual(productos[-1], p_nuevo)

    def test_rutas_alias_compatibles(self):
        self.assertEqual(self.client.get("/index.html").status_code, 200)

        self.assertEqual(self.client.get("/catalogo.html").status_code, 200)


class SiteStatisticsTests(TestCase):
    def setUp(self):
        SiteStatistics.objects.all().delete()

    def test_singleton_get_or_create(self):
        stat1 = SiteStatistics.obtener()
        stat2 = SiteStatistics.obtener()
        self.assertEqual(stat1.pk, 1)
        self.assertEqual(stat2.pk, 1)
        self.assertEqual(SiteStatistics.objects.count(), 1)

    def test_singleton_save_fuerza_pk_1(self):
        stat = SiteStatistics(total_visitas=10)
        stat.save()
        stat2 = SiteStatistics(total_visitas=20)
        stat2.save()
        self.assertEqual(SiteStatistics.objects.count(), 1)
        self.assertEqual(SiteStatistics.objects.get(pk=1).total_visitas, 20)

    def test_incrementar_atomico(self):
        SiteStatistics.incrementar()
        SiteStatistics.incrementar()
        stat = SiteStatistics.obtener()
        self.assertEqual(stat.total_visitas, 2)
        self.assertIsNotNone(stat.ultima_visita)

    def test_middleware_cuenta_visitas_inicio_y_catalogo(self):
        self.assertEqual(SiteStatistics.obtener().total_visitas, 0)
        self.client.get(reverse("inicio"))
        self.assertEqual(SiteStatistics.obtener().total_visitas, 1)

        self.client.get(reverse("catalogo"))
        self.assertEqual(SiteStatistics.obtener().total_visitas, 2)

    def test_middleware_ignora_rutas_admin(self):
        admin_user = User.objects.create_superuser("admin_test", "a@test.com", "pass123")
        self.client.force_login(admin_user)

        self.assertEqual(SiteStatistics.obtener().total_visitas, 0)
        self.client.get("/admin/")
        self.client.get("/admin/catalogo/sitestatistics/")
        self.assertEqual(SiteStatistics.obtener().total_visitas, 0)

    def test_admin_sitestatistics_solo_lectura(self):
        admin_user = User.objects.create_superuser("admin_test2", "a2@test.com", "pass123")
        self.client.force_login(admin_user)
        resp = self.client.get(reverse("admin:catalogo_sitestatistics_changelist"))
        self.assertEqual(resp.status_code, 200)

        url_change = reverse("admin:catalogo_sitestatistics_change", args=[1])
        resp_change = self.client.get(url_change)
        self.assertEqual(resp_change.status_code, 200)
        self.assertContains(resp_change, "total_visitas")


class ModoEdicionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.cat = Categoria.objects.get(slug="tecnologia")
        cls.staff = User.objects.create_user("staff_edit", password="clave-staff-123", is_staff=True)
        cls.cliente = User.objects.create_user("cliente", password="clave-cliente-123", is_staff=False)
        cls.p1 = Producto.objects.create(
            nombre="Auriculares Pro",
            categoria=cls.cat,
            precio=Decimal("15000"),
            stock=5,
            destacado=True,
        )
        cls.p2 = Producto.objects.create(
            nombre="Mouse Gamer",
            categoria=cls.cat,
            precio=Decimal("12000"),
            stock=1,
            destacado=False,
        )

    def test_anonimo_no_puede_usar_endpoints_edicion(self):
        self.assertEqual(self.client.post(reverse("edicion_toggle")).status_code, 403)
        self.assertEqual(self.client.post(reverse("edicion_producto_crear")).status_code, 403)
        self.assertEqual(self.client.get(reverse("edicion_metricas")).status_code, 403)

    def test_usuario_no_staff_no_puede_entrar(self):
        resp = self.client.post(
            reverse("edicion_login"),
            data='{"username": "cliente", "password": "clave-cliente-123"}',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 401)

    def test_login_staff_y_persistencia_en_sesion(self):
        resp = self.client.post(
            reverse("edicion_login"),
            data='{"username": "staff_edit", "password": "clave-staff-123"}',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["modo_edicion"])

        # Persiste al navegar entre portada y catálogo
        resp_index = self.client.get(reverse("inicio"))
        self.assertContains(resp_index, "Modo Edición activo")
        resp_cat = self.client.get(reverse("catalogo"))
        self.assertContains(resp_cat, "Modo Edición activo")

        # Toggle desactiva
        resp_toggle = self.client.post(reverse("edicion_toggle"))
        self.assertEqual(resp_toggle.status_code, 200)
        self.assertFalse(resp_toggle.json()["modo_edicion"])

    def test_crear_producto_al_final_editar_pausar_reordenar_y_eliminar(self):
        self.client.force_login(self.staff)
        # Crear al final
        resp_crear = self.client.post(
            reverse("edicion_producto_crear"),
            data={
                "nombre": "Teclado Mecánico",
                "categoria": self.cat.id,
                "precio": "25000",
                "stock": "4",
                "destacado": "false",
                "activo": "true",
            },
        )
        self.assertEqual(resp_crear.status_code, 201)
        nuevo_id = resp_crear.json()["producto"]["id"]
        nuevo_orden = resp_crear.json()["producto"]["orden"]
        self.assertGreater(nuevo_orden, self.p2.orden)

        # Editar
        resp_edit = self.client.post(
            reverse("edicion_producto_editar", args=[nuevo_id]),
            data={
                "nombre": "Teclado Mecánico RGB",
                "categoria": self.cat.id,
                "precio": "28000",
                "stock": "6",
                "destacado": "true",
                "activo": "true",
            },
        )
        self.assertEqual(resp_edit.status_code, 200)
        self.assertEqual(resp_edit.json()["producto"]["nombre"], "Teclado Mecánico RGB")

        # Pausar
        resp_estado = self.client.post(reverse("edicion_producto_estado", args=[nuevo_id]))
        self.assertEqual(resp_estado.status_code, 200)
        self.assertFalse(resp_estado.json()["activo"])

        # Reordenar: poner nuevo_id primero
        resp_reorden = self.client.post(
            reverse("edicion_productos_reordenar"),
            data=f'{{"ids": [{nuevo_id}, {self.p1.id}, {self.p2.id}]}}',
            content_type="application/json",
        )
        self.assertEqual(resp_reorden.status_code, 200)
        p_nuevo_db = Producto.objects.get(pk=nuevo_id)
        p1_db = Producto.objects.get(pk=self.p1.id)
        self.assertLess(p_nuevo_db.orden, p1_db.orden)

        # Eliminar
        resp_del = self.client.post(reverse("edicion_producto_eliminar", args=[nuevo_id]))
        self.assertEqual(resp_del.status_code, 200)
        self.assertFalse(Producto.objects.filter(pk=nuevo_id).exists())

    def test_metricas_devuelve_resumen(self):
        from pedidos.models import ItemPedido, Pedido

        pedido = Pedido.objects.create(
            nombre="Juan Pérez",
            email="juan@example.com",
            estado=Pedido.Estado.PAGADO,
            total=Decimal("15000"),
        )
        ItemPedido.objects.create(pedido=pedido, producto=self.p1, cantidad=1)

        self.client.force_login(self.staff)
        resp = self.client.get(reverse("edicion_metricas"))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["pedidos"]["pagados"], 1)
        self.assertEqual(data["mas_vendidos"][0]["nombre"], "Auriculares Pro")
        self.assertTrue(any(b["id"] == self.p2.id for b in data["bajo_stock"]))



