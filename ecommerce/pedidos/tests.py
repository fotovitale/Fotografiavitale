from decimal import Decimal

from django.test import TestCase

from catalogo.models import Categoria, Producto

from .models import ItemPedido, Pedido


class PedidoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cat = Categoria.objects.get(slug="fotografia")
        cls.producto = Producto.objects.create(
            nombre="Promo 40 fotos", categoria=cat, precio=Decimal("23000"), stock=10
        )

    def test_item_copia_nombre_y_precio(self):
        pedido = Pedido.objects.create(nombre="Ana", email="ana@x.com")
        item = ItemPedido.objects.create(pedido=pedido, producto=self.producto, cantidad=2)
        self.assertEqual(item.nombre_producto, "Promo 40 fotos")
        self.assertEqual(item.precio_unitario, Decimal("23000"))

        # Cambiar el precio del producto no altera el pedido ya hecho.
        self.producto.precio = Decimal("30000")
        self.producto.save()
        item.refresh_from_db()
        self.assertEqual(item.precio_unitario, Decimal("23000"))
        self.assertEqual(pedido.recalcular_total(), Decimal("46000"))

    def test_to_mp_preference(self):
        pedido = Pedido.objects.create(nombre="Ana", email="ana@x.com")
        ItemPedido.objects.create(pedido=pedido, producto=self.producto, cantidad=1)
        pref = pedido.to_mp_preference(
            back_urls={"success": "https://x/ok"}, notification_url="https://x/webhook"
        )
        self.assertEqual(pref["external_reference"], str(pedido.codigo))
        self.assertEqual(pref["items"][0]["unit_price"], 23000.0)
        self.assertEqual(pref["payer"]["email"], "ana@x.com")
        self.assertEqual(pref["auto_return"], "approved")
        self.assertEqual(pref["notification_url"], "https://x/webhook")

    def test_crear_preferencia_suma_costo_de_envio(self):
        from unittest.mock import patch
        from pedidos.services.mercadopago import crear_preferencia

        pedido = Pedido.objects.create(nombre="Carlos", email="carlos@test.com")
        ItemPedido.objects.create(pedido=pedido, producto=self.producto, cantidad=1)

        with patch("pedidos.services.mercadopago.crear_preferencia_mp") as mock_mp:
            mock_mp.return_value = {
                "id": "pref-12345",
                "init_point": "https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=pref-12345"
            }
            url = crear_preferencia(pedido, costo_envio=3500, envio_nombre="Andreani Domicilio")
            self.assertIn("pref_id=pref-12345", url)
            pedido.refresh_from_db()
            self.assertEqual(pedido.mp_preference_id, "pref-12345")

            # Validar que los items incluyan el producto y el costo de envío
            items_enviados = mock_mp.call_args[1]["items"]
            self.assertEqual(len(items_enviados), 2)
            self.assertEqual(items_enviados[0]["title"], "Promo 40 fotos")
            self.assertEqual(items_enviados[1]["id"], "ENVIO")
            self.assertEqual(items_enviados[1]["unit_price"], 3500.0)
            self.assertIn("Andreani Domicilio", items_enviados[1]["title"])

    def test_crear_preferencia_mp_respeta_protocolo_local(self):
        from unittest.mock import patch, MagicMock
        from pedidos.services.mercadopago import crear_preferencia_mp

        with patch("mercadopago.SDK") as mock_sdk_class:
            mock_sdk = MagicMock()
            mock_sdk_class.return_value = mock_sdk
            mock_pref = MagicMock()
            mock_sdk.preference.return_value = mock_pref
            mock_pref.create.return_value = {
                "status": 201,
                "response": {"id": "pref-local-1", "init_point": "https://mp.com/checkout"}
            }

            local_back_urls = {
                "success": "http://127.0.0.1:8000/pago/exitoso/",
                "failure": "http://127.0.0.1:8000/carrito/",
                "pending": "http://127.0.0.1:8000/pago/exitoso/",
            }
            items = [{"title": "Test", "quantity": 1, "unit_price": 500.0}]

            crear_preferencia_mp(items=items, back_urls=local_back_urls)

            mock_pref.create.assert_called_once()
            called_pref_data = mock_pref.create.call_args[0][0]
            # Debe respetar el protocolo http:// sin reemplazarlo por https://
            self.assertEqual(called_pref_data["back_urls"]["success"], "http://127.0.0.1:8000/pago/exitoso/")
            self.assertEqual(called_pref_data["back_urls"]["failure"], "http://127.0.0.1:8000/carrito/")
            # En http no debe enviar auto_return para evitar error 400 de MP
            self.assertNotIn("auto_return", called_pref_data)


class WhatsAppNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cat = Categoria.objects.get(slug="fotografia")
        cls.producto = Producto.objects.create(
            nombre="Cuadro 20x30",
            categoria=cat,
            precio=Decimal("15000"),
            stock=5,
            requiere_fotos=True,
        )

    def setUp(self):
        self.pedido = Pedido.objects.create(
            nombre="Lucía",
            apellido="Gómez",
            email="lucia@ejemplo.com",
            telefono="5492615551234",
            calle="San Martín",
            numero="450",
            localidad="Mendoza",
            codigo_postal="5500",
            envio_nombre="Andreani",
            envio_modalidad="A Domicilio",
            costo_envio=Decimal("2500"),
            requiere_fotos=True,
            subtotal=Decimal("30000"),
            total=Decimal("32500"),
            estado=Pedido.Estado.PAGADO,
        )
        self.item = ItemPedido.objects.create(
            pedido=self.pedido,
            producto=self.producto,
            nombre_producto="Cuadro 20x30",
            precio_unitario=Decimal("15000"),
            cantidad=2,
        )

    def test_formatear_alerta_venta_contiene_campos_requeridos(self):
        from pedidos.services.whatsapp import formatear_alerta_venta

        mensaje = formatear_alerta_venta(self.pedido, payment_id="MP-998877")

        # 1. ID del pedido
        self.assertIn(f"#{self.pedido.id}", mensaje)
        self.assertIn(str(self.pedido.codigo)[:8].upper(), mensaje)

        # 2. Nombre y teléfono del cliente
        self.assertIn("Lucía Gómez", mensaje)
        self.assertIn("5492615551234", mensaje)
        self.assertIn("lucia@ejemplo.com", mensaje)

        # 3. Detalle de productos
        self.assertIn("2x Cuadro 20x30", mensaje)

        # 4. Total pagado y subtotal
        self.assertIn("$32.500,00", mensaje)

        # 5. Método de pago y comprobante
        self.assertIn("MP-998877", mensaje)
        self.assertIn("APROBADO", mensaje)

        # 6. Alerta de fotos requeridas
        self.assertIn("FOTOS REQUERIDAS", mensaje)

    def test_enviar_alerta_venta_idempotencia_y_marcado_en_bd(self):
        from unittest.mock import patch, MagicMock
        from pedidos.services.whatsapp import enviar_alerta_venta_whatsapp

        self.assertFalse(self.pedido.alerta_whatsapp_enviada)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"messages": [{"id": "wamid.HBgL..."}]}'

        with patch("requests.post", return_value=mock_resp):
            # Primer envío sincrónico (async_call=False)
            resultado1 = enviar_alerta_venta_whatsapp(self.pedido, payment_id="1234", async_call=False)
            self.assertTrue(resultado1)

            self.pedido.refresh_from_db()
            self.assertTrue(self.pedido.alerta_whatsapp_enviada)

            # Segundo envío: debe omitirse por idempotencia
            resultado2 = enviar_alerta_venta_whatsapp(self.pedido, payment_id="1234", async_call=False, force=False)
            self.assertFalse(resultado2)

            # Tercer envío forzado: debe ejecutarse
            resultado3 = enviar_alerta_venta_whatsapp(self.pedido, payment_id="1234", async_call=False, force=True)
            self.assertTrue(resultado3)

    def test_enviar_aviso_compra_cliente_y_alerta_local_plantillas_meta(self):
        from unittest.mock import patch, MagicMock
        from django.test import override_settings
        from pedidos.services.whatsapp import (
            enviar_aviso_compra_cliente,
            enviar_alerta_local,
            enviar_alerta_venta_whatsapp,
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"messages": [{"id": "wamid.HBgL..."}]}'

        with override_settings(
            WHATSAPP_API_URL="",
            WHATSAPP_PHONE_NUMBER_ID="1456763494196072",
            WHATSAPP_TOKEN="meta-access-token-test",
            WHATSAPP_BUSINESS_NUMBER="+542634779824",
        ):
            # 1. Probar enviar_aviso_compra_cliente individualmente
            with patch("requests.post", return_value=mock_resp) as mock_post:
                ok_cli = enviar_aviso_compra_cliente(self.pedido)
                self.assertTrue(ok_cli)
                mock_post.assert_called_once()
                args, kwargs = mock_post.call_args
                self.assertEqual(args[0], "https://graph.facebook.com/v20.0/1456763494196072/messages")
                self.assertEqual(kwargs["headers"]["Authorization"], "Bearer meta-access-token-test")
                payload_cli = kwargs["json"]
                self.assertEqual(payload_cli["to"], "5492615551234")
                self.assertEqual(payload_cli["type"], "template")
                self.assertEqual(payload_cli["template"]["name"], "aviso_compra_cliente")
                params_cli = payload_cli["template"]["components"][0]["parameters"]
                self.assertEqual(len(params_cli), 3)
                self.assertEqual(params_cli[0], {"type": "text", "text": "Lucía Gómez"})
                self.assertEqual(params_cli[1], {"type": "text", "text": str(self.pedido.id)})
                self.assertEqual(params_cli[2], {"type": "text", "text": "$32.500,00"})

            # 2. Probar enviar_alerta_local individualmente
            with patch("requests.post", return_value=mock_resp) as mock_post:
                ok_loc = enviar_alerta_local(self.pedido)
                self.assertTrue(ok_loc)
                mock_post.assert_called_once()
                args, kwargs = mock_post.call_args
                payload_loc = kwargs["json"]
                self.assertEqual(payload_loc["to"], "542634779824")
                self.assertEqual(payload_loc["type"], "template")
                self.assertEqual(payload_loc["template"]["name"], "alerta_nuevo_pedido")
                params_loc = payload_loc["template"]["components"][0]["parameters"]
                self.assertEqual(len(params_loc), 5)
                self.assertEqual(params_loc[0], {"type": "text", "text": str(self.pedido.id)})
                self.assertEqual(params_loc[1], {"type": "text", "text": "Lucía Gómez"})
                self.assertEqual(params_loc[2], {"type": "text", "text": "$32.500,00"})
                self.assertEqual(params_loc[3], {"type": "text", "text": "2x Cuadro 20x30"})
                self.assertEqual(params_loc[4], {"type": "text", "text": "Pendiente"})

            # 3. Probar doble envío secuencial desde el punto de entrada principal
            with patch("requests.post", return_value=mock_resp) as mock_post:
                ok_doble = enviar_alerta_venta_whatsapp(self.pedido, payment_id="PAY-111", async_call=False)
                self.assertTrue(ok_doble)
                self.assertEqual(mock_post.call_count, 2)
                primera_llamada = mock_post.call_args_list[0][1]["json"]
                segunda_llamada = mock_post.call_args_list[1][1]["json"]
                self.assertEqual(primera_llamada["template"]["name"], "aviso_compra_cliente")
                self.assertEqual(segunda_llamada["template"]["name"], "alerta_nuevo_pedido")

    def test_enviar_alerta_venta_no_bloqueante_inicia_hilo(self):
        import threading
        from unittest.mock import patch, MagicMock
        from pedidos.services.whatsapp import enviar_alerta_venta_whatsapp

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"messages": [{"id": "wamid.HBgL..."}]}'

        with patch("requests.post", return_value=mock_resp):
            hilo = enviar_alerta_venta_whatsapp(self.pedido, payment_id="PAY-ASYNC", async_call=True)
            self.assertIsInstance(hilo, threading.Thread)
            self.assertTrue(hilo.daemon)
            hilo.join(timeout=2.0)


class CorreoArgentinoServiceTests(TestCase):
    def setUp(self):
        self.pedido = Pedido.objects.create(
            nombre="Martín",
            apellido="Pérez",
            email="martin@test.com",
            telefono="2614445566",
            calle="Las Heras",
            numero="123",
            localidad="Mendoza",
            codigo_postal="5500",
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
        )

    def test_campos_modelo_pedido_correo_argentino(self):
        self.assertEqual(self.pedido.metodo_envio, "correo_argentino")
        self.assertIsNone(self.pedido.codigo_seguimiento)
        self.assertIsNone(self.pedido.etiqueta_envio)

    def test_cotizar_envio_mock_sin_credenciales(self):
        from pedidos.services.correo_argentino import cotizar_envio

        res = cotizar_envio(cp_destino="5500", peso=1.5, volumen=1200)
        self.assertTrue(res["exito"])
        self.assertEqual(res["costo"], Decimal("5000.00"))
        self.assertEqual(res["cp_destino"], "5500")

    def test_generar_etiqueta_mock_sin_credenciales(self):
        from pedidos.services.correo_argentino import generar_etiqueta

        res = generar_etiqueta(self.pedido)
        self.assertTrue(res["exito"])
        self.assertIn("https://", res["etiqueta_url"])
        self.assertTrue(res["codigo_seguimiento"].startswith("CA"))
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.codigo_seguimiento, res["codigo_seguimiento"])
        self.assertEqual(self.pedido.etiqueta_envio, res["etiqueta_url"])

    def test_consultar_tracking_mock_sin_credenciales(self):
        from pedidos.services.correo_argentino import consultar_tracking

        res = consultar_tracking("CA000000001AR")
        self.assertTrue(res["exito"])
        self.assertEqual(res["estado"], "En tránsito")
        self.assertEqual(res["codigo"], "CA000000001AR")


class SeguridadYAntifraudeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cat = Categoria.objects.get(slug="fotografia")
        cls.prod = Producto.objects.create(
            nombre="Trípode Profesional",
            categoria=cat,
            precio=Decimal("40000.00"),
            stock=5,
            activo=True,
        )

    def test_admin_ofuscado_en_panel_y_admin_antiguo_404(self):
        # La ruta /admin/ ya no debe existir (devuelve 404)
        resp_old = self.client.get("/admin/")
        self.assertEqual(resp_old.status_code, 404)

        # La nueva ruta /panel/ responde (302 al login del panel)
        resp_new = self.client.get("/panel/")
        self.assertIn(resp_new.status_code, (200, 302))

    def test_cabeceras_seguridad_en_settings(self):
        from config import settings as raw_settings

        self.assertTrue(raw_settings.SECURE_BROWSER_XSS_FILTER)
        self.assertTrue(raw_settings.SECURE_CONTENT_TYPE_NOSNIFF)
        self.assertEqual(raw_settings.CSRF_COOKIE_SECURE, not raw_settings.DEBUG)
        self.assertEqual(raw_settings.SESSION_COOKIE_SECURE, not raw_settings.DEBUG)

    def test_webhook_antifraude_aprueba_pago_valido_y_rechaza_monto_o_estado_falso(self):
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse

        with override_settings(MERCADOPAGO_WEBHOOK_SECRET=""):
            self._ejecutar_casos_antifraude_pago(patch, reverse)

    def _ejecutar_casos_antifraude_pago(self, patch, reverse):

        pedido = Pedido.objects.create(
            nombre="Federico",
            apellido="Alonso",
            email="fede@test.com",
            telefono="2615551111",
            subtotal=Decimal("40000.00"),
            total=Decimal("45000.00"),
            costo_envio=Decimal("5000.00"),
            estado=Pedido.Estado.PENDIENTE,
        )
        ItemPedido.objects.create(
            pedido=pedido,
            producto=self.prod,
            nombre_producto=self.prod.nombre,
            precio_unitario=self.prod.precio,
            cantidad=1,
        )

        # Caso 1: Intento de fraude con monto menor al total del pedido ($100 en lugar de $45000)
        with patch("pedidos.services.mercadopago.consultar_pago_mp") as mock_api:
            mock_api.return_value = {
                "id": "pay-fraude-1",
                "status": "approved",
                "transaction_amount": 100.00,
                "external_reference": str(pedido.id),
            }
            resp_fraude = self.client.post(
                reverse("webhook_mercadopago"),
                data='{"data": {"id": "pay-fraude-1"}, "status": "approved"}',
                content_type="application/json",
            )
            self.assertEqual(resp_fraude.status_code, 400)
            pedido.refresh_from_db()
            self.assertEqual(pedido.estado, Pedido.Estado.PENDIENTE)

        # Caso 2: Intento de fraude enviando JSON con status 'approved' pero en la API de MP está 'pending'
        with patch("pedidos.services.mercadopago.consultar_pago_mp") as mock_api:
            mock_api.return_value = {
                "id": "pay-fraude-2",
                "status": "pending",
                "transaction_amount": 45000.00,
                "external_reference": str(pedido.id),
            }
            resp_pending = self.client.post(
                reverse("webhook_mercadopago"),
                data='{"data": {"id": "pay-fraude-2"}, "status": "approved"}',
                content_type="application/json",
            )
            self.assertEqual(resp_pending.status_code, 400)
            pedido.refresh_from_db()
            self.assertEqual(pedido.estado, Pedido.Estado.PENDIENTE)

        # Caso 3: Pago legítimo verificado en la API de MP ('approved' y monto exacto = 45000.00)
        with patch("pedidos.services.mercadopago.consultar_pago_mp") as mock_api:
            mock_api.return_value = {
                "id": "pay-real-999",
                "status": "approved",
                "status_detail": "accredited",
                "transaction_amount": 45000.00,
                "payment_type_id": "credit_card",
                "external_reference": str(pedido.id),
            }
            resp_ok = self.client.post(
                reverse("webhook_mercadopago"),
                data='{"data": {"id": "pay-real-999"}}',
                content_type="application/json",
            )
            self.assertEqual(resp_ok.status_code, 200)
            pedido.refresh_from_db()
            self.assertEqual(pedido.estado, Pedido.Estado.PAGADO)


class MiCorreoIntegrationTests(TestCase):
    """Suite unitaria completa para MiCorreoService y acción Jazzmin con respuestas mockeadas."""

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.models import User

        cls.admin_user = User.objects.create_superuser(
            "admin_micorreo", "admin@vitale.com", "AdminPass123!"
        )
        cls.cat = Categoria.objects.get(slug="fotografia")
        cls.producto = Producto.objects.create(
            nombre="Fotolibro Premium 20x30",
            categoria=cls.cat,
            precio=Decimal("18000.00"),
            stock=15,
            peso_gramos=600,
            alto_cm=10,
            ancho_cm=22,
            largo_cm=32,
            activo=True,
        )

    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    def _mock_response(self, status_code=200, json_data=None, text=""):
        from unittest.mock import MagicMock

        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = json_data if json_data is not None else {}
        resp.text = text or (str(json_data) if json_data is not None else "")
        return resp

    def test_configuracion_urls_test_y_prod(self):
        from django.test import override_settings
        from services.micorreo import MiCorreoService

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_CUSTOMER_ID="0002017156",
            MICORREO_ORIGIN_CP="5570",
        ):
            srv_test = MiCorreoService()
            self.assertEqual(srv_test.base_url, "https://apitest.correoargentino.com.ar/micorreo/v1")
            self.assertEqual(srv_test.customer_id, "0002017156")
            self.assertEqual(srv_test.origin_cp, "5570")

        with override_settings(MICORREO_ENV="prod"):
            srv_prod = MiCorreoService()
            self.assertEqual(srv_prod.base_url, "https://api.correoargentino.com.ar/micorreo/v1")

    def test_autenticacion_basic_auth_y_cache_jwt(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.test import override_settings
        from django.utils import timezone
        from services.micorreo import MiCorreoService

        exp_futura = (timezone.localtime() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        mock_token_resp = self._mock_response(
            200,
            {"token": "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.mock", "expires": exp_futura},
        )

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="usuario_api",
            MICORREO_PASSWORD="password_api",
        ):
            srv = MiCorreoService()
            with patch("services.micorreo.requests.post", return_value=mock_token_resp) as mock_post:
                token_1 = srv.obtener_token()
                token_2 = srv.obtener_token()

                self.assertEqual(token_1, "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.mock")
                self.assertEqual(token_2, token_1)
                # Debe haber llamado a POST /token una sola vez gracias a django.core.cache
                self.assertEqual(mock_post.call_count, 1)
                args, kwargs = mock_post.call_args
                self.assertEqual(args[0], "https://apitest.correoargentino.com.ar/micorreo/v1/token")
                self.assertEqual(kwargs["auth"], ("usuario_api", "password_api"))

    def test_cotizar_rates_packages_domicilio_y_sucursal(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.test import override_settings
        from django.utils import timezone
        from services.micorreo import MiCorreoService

        exp_futura = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        resp_token = self._mock_response(200, {"token": "jwt-rates-token", "expires": exp_futura})
        resp_rates = self._mock_response(
            200,
            {
                "customerId": "0002017156",
                "validTo": "2026-11-27T20:00:00-03:00",
                "rates": [
                    {
                        "deliveredType": "D",
                        "productType": "CP",
                        "productName": "Correo Argentino Clasico",
                        "price": 6450.0,
                        "deliveryTimeMin": "3",
                        "deliveryTimeMax": "6",
                    },
                    {
                        "deliveredType": "S",
                        "productType": "CP",
                        "productName": "Correo Argentino Clasico",
                        "price": 4590.0,
                        "deliveryTimeMin": "2",
                        "deliveryTimeMax": "5",
                    },
                ],
            },
        )

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="user_ca",
            MICORREO_PASSWORD="pass_ca",
            MICORREO_CUSTOMER_ID="0002017156",
            MICORREO_ORIGIN_CP="5570",
        ):
            srv = MiCorreoService()
            with patch("services.micorreo.requests.post", side_effect=[resp_token, resp_rates]) as mock_post:
                items = [{"quantity": 2, "weight": 600, "height": 10, "width": 22, "length": 32}]
                resultado = srv.cotizar(cp_destino="1425", items=items)

                self.assertEqual(resultado["modo"], "test")
                self.assertEqual(len(resultado["rates"]), 2)
                self.assertEqual(resultado["rates"][0]["deliveredType"], "D")
                self.assertEqual(resultado["rates"][1]["deliveredType"], "S")

                # Verificar llamada a /rates/packages con deliveredType=None y Bearer JWT
                rates_call = mock_post.call_args_list[1]
                self.assertEqual(
                    rates_call[0][0],
                    "https://apitest.correoargentino.com.ar/micorreo/v1/rates/packages",
                )
                self.assertEqual(
                    rates_call[1]["headers"]["Authorization"],
                    "Bearer jwt-rates-token",
                )
                payload_enviado = rates_call[1]["json"]
                self.assertEqual(payload_enviado["customerId"], "0002017156")
                self.assertEqual(payload_enviado["postalCodeOrigin"], "5570")
                self.assertEqual(payload_enviado["postalCodeDestination"], "1425")
                self.assertIsNone(payload_enviado["deliveredType"])
                self.assertEqual(payload_enviado["dimensions"], items)

    def test_cotizar_validaciones_peso_y_suma_lados(self):
        from services.micorreo import MiCorreoService, MiCorreoValidationError

        srv = MiCorreoService()

        # Peso 0 g (inválido, mínimo 1 g)
        with self.assertRaises(MiCorreoValidationError):
            srv.cotizar("5500", [{"quantity": 1, "weight": 0, "height": 15, "width": 15, "length": 15}])

        # Peso > 50000 g (inválido)
        with self.assertRaises(MiCorreoValidationError):
            srv.cotizar("5500", [{"quantity": 2, "weight": 30000, "height": 15, "width": 15, "length": 15}])

        # Suma de lados > 300 cm (120 + 100 + 90 = 310 cm)
        with self.assertRaises(MiCorreoValidationError):
            srv.cotizar("5500", [{"quantity": 1, "weight": 1000, "height": 120, "width": 100, "length": 90}])

    def test_obtener_sucursales_filtra_activas_con_pickup_availability(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.test import override_settings
        from django.utils import timezone
        from services.micorreo import MiCorreoService, MiCorreoValidationError

        exp_futura = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        resp_token = self._mock_response(200, {"token": "jwt-agencies", "expires": exp_futura})
        resp_agencies = self._mock_response(
            200,
            [
                {
                    "code": "M5570",
                    "name": "San Martín Mendoza",
                    "status": "ACTIVE",
                    "services": {"packageReception": True, "pickupAvailability": True},
                    "location": {"address": {"streetName": "9 de Julio", "streetNumber": "250"}},
                },
                {
                    "code": "M9998",
                    "name": "Sucursal Sin Retiro",
                    "status": "ACTIVE",
                    "services": {"packageReception": True, "pickupAvailability": False},
                },
                {
                    "code": "M9999",
                    "name": "Sucursal Inactiva",
                    "status": "INACTIVE",
                    "services": {"packageReception": True, "pickupAvailability": True},
                },
            ],
        )

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="user_ca",
            MICORREO_PASSWORD="pass_ca",
            MICORREO_CUSTOMER_ID="0002017156",
        ):
            srv = MiCorreoService()
            with patch("services.micorreo.requests.post", return_value=resp_token), patch(
                "services.micorreo.requests.get", return_value=resp_agencies
            ) as mock_get:
                sucursales = srv.obtener_sucursales(province_code="M")
                self.assertEqual(len(sucursales), 1)
                self.assertEqual(sucursales[0]["code"], "M5570")

                mock_get.assert_called_once()
                self.assertEqual(
                    mock_get.call_args[1]["params"],
                    {"customerId": "0002017156", "provinceCode": "M"},
                )

            # Código de provincia inválido
            with self.assertRaises(MiCorreoValidationError):
                srv.obtener_sucursales(province_code="INVALID")

    def test_importar_envio_domicilio_y_sucursal_y_tracking(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.test import override_settings
        from django.utils import timezone
        from services.micorreo import MiCorreoService, MiCorreoValidationError

        exp_futura = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        resp_token = self._mock_response(200, {"token": "jwt-import", "expires": exp_futura})
        resp_import = self._mock_response(
            200,
            {"createdAt": "2026-11-27T04:30:00-03:00", "shippingId": "SHIP-000123"},
        )
        resp_tracking = self._mock_response(
            200,
            [
                {
                    "id": "SHIP-000123",
                    "productId": "CP",
                    "trackingNumber": "00020171560000123",
                    "events": [
                        {"event": "PREIMPOSICION", "date": "27-11-2026 04:30", "branch": "SAN MARTIN"}
                    ],
                }
            ],
        )

        pedido_dom = Pedido.objects.create(
            nombre="Laura",
            apellido="Sosa",
            email="laura@test.com",
            telefono="2615554433",
            calle="Belgrano",
            numero="850",
            piso_depto="Piso 3 B",
            localidad="Ciudad de Mendoza",
            provincia_codigo="M",
            codigo_postal="5500",
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
            tipo_entrega=Pedido.TipoEntrega.DOMICILIO,
            costo_envio=Decimal("6450.00"),
            subtotal=Decimal("36000.00"),
            total=Decimal("42450.00"),
            estado=Pedido.Estado.PAGADO,
        )
        ItemPedido.objects.create(
            pedido=pedido_dom,
            producto=self.producto,
            nombre_producto=self.producto.nombre,
            precio_unitario=self.producto.precio,
            cantidad=2,
        )

        pedido_suc = Pedido.objects.create(
            nombre="Diego",
            apellido="Luna",
            email="diego@test.com",
            telefono="2634112233",
            codigo_postal="5570",
            provincia_codigo="M",
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
            tipo_entrega=Pedido.TipoEntrega.SUCURSAL,
            sucursal_codigo="M5570",
            costo_envio=Decimal("4590.00"),
            subtotal=Decimal("18000.00"),
            total=Decimal("22590.00"),
            estado=Pedido.Estado.PAGADO,
        )
        ItemPedido.objects.create(
            pedido=pedido_suc,
            producto=self.producto,
            nombre_producto=self.producto.nombre,
            precio_unitario=self.producto.precio,
            cantidad=1,
        )

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="user_ca",
            MICORREO_PASSWORD="pass_ca",
            MICORREO_CUSTOMER_ID="0002017156",
        ):
            srv = MiCorreoService()
            with patch(
                "services.micorreo.requests.post",
                side_effect=[resp_token, resp_import, resp_import],
            ) as mock_post, patch(
                "services.micorreo.requests.get",
                return_value=resp_tracking,
            ) as mock_get:
                # 1. Importación a Domicilio ('D')
                res_dom = srv.importar_envio(pedido_dom)
                self.assertEqual(res_dom["shippingId"], "SHIP-000123")
                payload_dom = mock_post.call_args_list[1][1]["json"]
                self.assertEqual(payload_dom["customerId"], "0002017156")
                self.assertEqual(payload_dom["extOrderId"], str(pedido_dom.id))
                self.assertEqual(payload_dom["shipping"]["productType"], "CP")
                self.assertEqual(payload_dom["shipping"]["deliveryType"], "D")
                self.assertIsNone(payload_dom["shipping"]["agency"])
                self.assertEqual(payload_dom["shipping"]["declaredValue"], 36000.0)
                self.assertIsInstance(payload_dom["shipping"]["weight"], int)
                self.assertEqual(payload_dom["shipping"]["weight"], 1200)  # 2 * 600g
                self.assertEqual(payload_dom["shipping"]["height"], 20)    # 2 * 10cm
                self.assertEqual(payload_dom["shipping"]["width"], 22)
                self.assertEqual(payload_dom["shipping"]["length"], 32)
                self.assertEqual(payload_dom["shipping"]["address"]["provinceCode"], "M")

                # 2. Importación a Sucursal ('S') - usa JWT en caché sin nuevo POST /token
                res_suc = srv.importar_envio(pedido_suc)
                self.assertEqual(res_suc["shippingId"], "SHIP-000123")
                payload_suc = mock_post.call_args_list[2][1]["json"]
                self.assertEqual(payload_suc["shipping"]["deliveryType"], "S")
                self.assertEqual(payload_suc["shipping"]["agency"], "M5570")
                self.assertEqual(payload_suc["shipping"]["weight"], 600)

                # 3. Seguimiento GET /shipping/tracking
                eventos = srv.consultar_tracking("SHIP-000123")
                self.assertEqual(len(eventos), 1)
                self.assertEqual(eventos[0]["trackingNumber"], "00020171560000123")
                mock_get.assert_called_once()
                self.assertEqual(mock_get.call_args[1]["json"], {"shippingId": "SHIP-000123"})

            # Validar error si tipo_entrega == 'S' no tiene sucursal_codigo
            pedido_suc.sucursal_codigo = None
            with self.assertRaises(MiCorreoValidationError):
                srv.importar_envio(pedido_suc)

    def test_accion_admin_jazzmin_importar_envio_micorreo(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse
        from django.utils import timezone

        exp_futura = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        resp_token = self._mock_response(200, {"token": "jwt-admin", "expires": exp_futura})
        resp_import = self._mock_response(
            200,
            {"createdAt": "2026-11-27T04:35:00-03:00", "shippingId": "SHIP-ADMIN-777"},
        )

        pedido_pago = Pedido.objects.create(
            nombre="Valentina",
            apellido="Díaz",
            email="valen@test.com",
            telefono="2617776655",
            calle="San Martín",
            numero="120",
            localidad="San Martín",
            provincia_codigo="M",
            codigo_postal="5570",
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
            tipo_entrega=Pedido.TipoEntrega.DOMICILIO,
            subtotal=Decimal("18000.00"),
            total=Decimal("23000.00"),
            estado=Pedido.Estado.PAGADO,
        )
        ItemPedido.objects.create(
            pedido=pedido_pago,
            producto=self.producto,
            cantidad=1,
        )

        pedido_pendiente = Pedido.objects.create(
            nombre="Pedro",
            apellido="SinPago",
            email="pedro@test.com",
            telefono="2610000000",
            calle="Mitre",
            numero="50",
            localidad="Mendoza",
            codigo_postal="5500",
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
            tipo_entrega=Pedido.TipoEntrega.DOMICILIO,
            subtotal=Decimal("18000.00"),
            total=Decimal("23000.00"),
            estado=Pedido.Estado.PENDIENTE,
        )

        self.client.force_login(self.admin_user)
        url_changelist = reverse("admin:pedidos_pedido_changelist")

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="user_ca",
            MICORREO_PASSWORD="pass_ca",
        ):
            with patch(
                "services.micorreo.requests.post",
                side_effect=[resp_token, resp_import],
            ):
                resp = self.client.post(
                    url_changelist,
                    {
                        "action": "importar_envio_micorreo",
                        "_selected_action": [str(pedido_pago.id), str(pedido_pendiente.id)],
                    },
                    follow=True,
                )
                self.assertEqual(resp.status_code, 200)

        pedido_pago.refresh_from_db()
        pedido_pendiente.refresh_from_db()

        self.assertTrue(pedido_pago.envio_importado_micorreo)
        self.assertEqual(pedido_pago.tracking_number, "SHIP-ADMIN-777")
        self.assertFalse(pedido_pendiente.envio_importado_micorreo)


class GoCuotasIntegrationTests(TestCase):
    """Suite unitaria completa para GOcuotas API Redirect V1 (servicio, checkout, webhook idempotente y UI)."""

    @classmethod
    def setUpTestData(cls):
        cls.cat = Categoria.objects.get(slug="fotografia")
        cls.producto = Producto.objects.create(
            nombre="Cámara Instantánea Mini",
            categoria=cls.cat,
            precio=Decimal("20000.00"),
            stock=10,
            peso_gramos=450,
            alto_cm=12,
            ancho_cm=15,
            largo_cm=15,
            activo=True,
        )

    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    def _mock_http(self, status_code=200, json_data=None, text=""):
        from unittest.mock import MagicMock

        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = json_data if json_data is not None else {}
        resp.text = text or (str(json_data) if json_data is not None else "")
        return resp

    def test_seleccion_entorno_sandbox_y_prod(self):
        from django.test import override_settings
        from services.gocuotas import GoCuotasService

        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_secret_key",
            GOCUOTAS_PROD_API_KEY="prod_secret_key",
        ):
            srv_sb = GoCuotasService()
            self.assertEqual(srv_sb.base_url, "https://sandbox.gocuotas.com/api_redirect/v1")
            self.assertEqual(srv_sb.api_key, "sb_secret_key")
            self.assertTrue(srv_sb.tiene_credenciales)

        with override_settings(
            GOCUOTAS_ENV="prod",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_secret_key",
            GOCUOTAS_PROD_API_KEY="prod_secret_key",
        ):
            srv_prod = GoCuotasService()
            self.assertEqual(srv_prod.base_url, "https://www.gocuotas.com/api_redirect/v1")
            self.assertEqual(srv_prod.api_key, "prod_secret_key")
            self.assertTrue(srv_prod.tiene_credenciales)

    def test_autenticacion_cache_token_y_renovacion_automatica_en_401(self):
        from unittest.mock import patch
        from django.test import override_settings
        from services.gocuotas import GoCuotasService

        resp_auth_1 = self._mock_http(200, {"token": "bearer-token-inicial"})
        resp_auth_2 = self._mock_http(200, {"token": "bearer-token-renovado"})
        resp_401 = self._mock_http(401, {"error": "Unauthorized"}, text="Unauthorized")
        resp_orden_ok = self._mock_http(
            200,
            {"id": 98765, "amount_in_cents": 2400000, "status": "approved", "number_of_installments": 4},
        )

        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="ventas@fotografiavitale.com.ar",
            GOCUOTAS_SANDBOX_API_KEY="api_key_sandbox_123",
        ):
            srv = GoCuotasService()
            with patch(
                "services.gocuotas.requests.post",
                side_effect=[resp_auth_1, resp_auth_2],
            ) as mock_post, patch(
                "services.gocuotas.requests.request",
                side_effect=[resp_401, resp_orden_ok],
            ) as mock_req:
                # 1. Primera obtención y lectura desde caché
                t1 = srv.obtener_token()
                t2 = srv.obtener_token()
                self.assertEqual(t1, "bearer-token-inicial")
                self.assertEqual(t2, "bearer-token-inicial")
                self.assertEqual(mock_post.call_count, 1)

                # 2. Al consultar una orden y recibir 401, debe renovar token y reintentar
                orden = srv.consultar_orden(98765)
                self.assertEqual(orden["status"], "approved")
                self.assertEqual(mock_post.call_count, 2)
                self.assertEqual(mock_req.call_count, 2)
                self.assertEqual(
                    mock_req.call_args_list[0][1]["headers"]["Authorization"],
                    "Bearer bearer-token-inicial",
                )
                self.assertEqual(
                    mock_req.call_args_list[1][1]["headers"]["Authorization"],
                    "Bearer bearer-token-renovado",
                )

    def test_crear_checkout_envia_monto_en_centavos_con_envio_y_guarda_url(self):
        from unittest.mock import patch
        from django.test import RequestFactory, override_settings
        from services.gocuotas import GoCuotasService

        pedido = Pedido.objects.create(
            nombre="Camila",
            apellido="Rojas",
            email="camila@test.com",
            telefono="+54 9 261 456-7890",
            metodo_pago=Pedido.MetodoPago.GOCUOTAS,
            subtotal=Decimal("40000.00"),
            costo_envio=Decimal("4500.50"),
            total=Decimal("44500.50"),
            estado=Pedido.Estado.PENDIENTE,
        )
        req = RequestFactory().post("/checkout/")

        resp_auth = self._mock_http(200, {"token": "gc-jwt-token"})
        resp_checkout = self._mock_http(
            200,
            {"url_init": "https://sandbox.gocuotas.com/checkouts/chk_998877"},
        )

        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_key",
        ):
            srv = GoCuotasService()
            with patch("services.gocuotas.requests.post", return_value=resp_auth), patch(
                "services.gocuotas.requests.request", return_value=resp_checkout
            ) as mock_req:
                url_pago = srv.crear_checkout(pedido, request=req)

                self.assertEqual(url_pago, "https://sandbox.gocuotas.com/checkouts/chk_998877")
                pedido.refresh_from_db()
                self.assertEqual(
                    pedido.gocuotas_checkout_url,
                    "https://sandbox.gocuotas.com/checkouts/chk_998877",
                )

                payload = mock_req.call_args[1]["json"]
                self.assertEqual(payload["amount_in_cents"], 4450050)
                self.assertEqual(payload["order_reference_id"], str(pedido.id))
                self.assertEqual(payload["email"], "camila@test.com")
                self.assertEqual(payload["phone_number"], 2614567890)
                self.assertIn("/pago/gocuotas/exitoso/", payload["url_success"])
                self.assertIn("/pago/gocuotas/fallido/", payload["url_failure"])
                self.assertIn("/webhooks/gocuotas/", payload["webhook_url"])

    def test_checkout_endpoint_fallback_sin_credenciales_y_exito_con_credenciales(self):
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse

        session = self.client.session
        session["carrito"] = {str(self.producto.id): 2}
        session.save()

        datos_post = {
            "nombre": "Nicolás",
            "apellido": "Vega",
            "email": "nico@test.com",
            "telefono": "2615559988",
            "envio_modalidad": "LOCAL",
            "envio_nombre": "Retiro por el local",
            "costo_envio": "0",
            "metodo_pago": "gocuotas",
        }

        # 1. Sin credenciales en .env -> devuelve 503 controlado sin romper el carrito
        with override_settings(GOCUOTAS_EMAIL="", GOCUOTAS_SANDBOX_API_KEY=""):
            resp_disabled = self.client.post(
                reverse("checkout"),
                datos_post,
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(resp_disabled.status_code, 503)
            self.assertEqual(resp_disabled.json()["status"], "error")
            # El carrito sigue intacto para que el cliente elija otro medio
            self.assertEqual(self.client.session.get("carrito"), {str(self.producto.id): 2})

        # 2. Con credenciales activas -> crea pedido pendiente y retorna checkout_url
        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_key",
        ):
            with patch(
                "services.gocuotas.GoCuotasService.crear_checkout",
                return_value="https://sandbox.gocuotas.com/checkouts/orden_555",
            ):
                resp_ok = self.client.post(
                    reverse("checkout"),
                    datos_post,
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp_ok.status_code, 200)
                body = resp_ok.json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(body["metodo_pago"], "gocuotas")
                self.assertEqual(
                    body["checkout_url"],
                    "https://sandbox.gocuotas.com/checkouts/orden_555",
                )

                pedido = Pedido.objects.get(id=body["pedido_id"])
                self.assertEqual(pedido.metodo_pago, Pedido.MetodoPago.GOCUOTAS)
                self.assertEqual(pedido.estado, Pedido.Estado.PENDIENTE)
                self.assertEqual(pedido.total, Decimal("40000.00"))

    def test_webhook_gocuotas_idempotencia_y_validacion_antifraude(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse
        from .models import Pago

        pedido = Pedido.objects.create(
            nombre="Sofía",
            apellido="Castro",
            email="sofia@test.com",
            telefono="2613332211",
            metodo_pago=Pedido.MetodoPago.GOCUOTAS,
            subtotal=Decimal("40000.00"),
            costo_envio=Decimal("5000.00"),
            total=Decimal("45000.00"),
            estado=Pedido.Estado.PENDIENTE,
        )
        ItemPedido.objects.create(
            pedido=pedido,
            producto=self.producto,
            nombre_producto=self.producto.nombre,
            precio_unitario=self.producto.precio,
            cantidad=2,
        )

        stock_inicial = self.producto.stock  # 10

        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_key",
        ), patch("pedidos.services.whatsapp.enviar_alerta_venta_whatsapp") as mock_wsp:
            # Caso A: Antifraude — monto en centavos manipulado (1000 != 4500000)
            with patch(
                "services.gocuotas.GoCuotasService.consultar_orden",
                return_value={"id": 333111, "status": "approved", "amount_in_cents": 1000},
            ):
                resp_fraude = self.client.post(
                    reverse("webhook_gocuotas"),
                    data=json.dumps(
                        {"order_id": 333111, "order_reference_id": str(pedido.id), "status": "approved"}
                    ),
                    content_type="application/json",
                )
                self.assertEqual(resp_fraude.status_code, 400)
                pedido.refresh_from_db()
                self.assertEqual(pedido.estado, Pedido.Estado.PENDIENTE)

            # Caso B: Primer webhook válido -> pasa a PAGADO, descuenta stock (10 -> 8) y dispara WhatsApp
            orden_valida = {
                "id": 777999,
                "status": "approved",
                "amount_in_cents": 4500000,
                "number_of_installments": 4,
            }
            with patch(
                "services.gocuotas.GoCuotasService.consultar_orden",
                return_value=orden_valida,
            ):
                resp_1 = self.client.post(
                    reverse("webhook_gocuotas"),
                    data=json.dumps(
                        {"order_id": 777999, "order_reference_id": str(pedido.id), "status": "approved"}
                    ),
                    content_type="application/json",
                )
                self.assertEqual(resp_1.status_code, 200)
                self.assertTrue(resp_1.json()["idempotent_new_transition"])

                pedido.refresh_from_db()
                self.producto.refresh_from_db()
                self.assertEqual(pedido.estado, Pedido.Estado.PAGADO)
                self.assertEqual(pedido.gocuotas_order_id, "777999")
                self.assertEqual(self.producto.stock, stock_inicial - 2)
                self.assertEqual(mock_wsp.call_count, 1)
                self.assertEqual(Pago.objects.filter(pedido=pedido).count(), 1)

                # Caso C: Segundo webhook duplicado -> 200 OK idempotente (NO descuenta stock ni reenvía alerta)
                resp_2 = self.client.post(
                    reverse("webhook_gocuotas"),
                    data=json.dumps(
                        {"order_id": 777999, "order_reference_id": str(pedido.id), "status": "approved"}
                    ),
                    content_type="application/json",
                )
                self.assertEqual(resp_2.status_code, 200)
                self.assertFalse(resp_2.json()["idempotent_new_transition"])

                self.producto.refresh_from_db()
                self.assertEqual(self.producto.stock, stock_inicial - 2)
                self.assertEqual(mock_wsp.call_count, 1)
                self.assertEqual(Pago.objects.filter(pedido=pedido).count(), 1)

    def test_carrito_ui_gocuotas_cuotas_y_retornos_success_failure(self):
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse

        # 1. Verificar tarjeta GOcuotas y cálculo de 4 cuotas en carrito.html ($20.000 / 4 = $5.000)
        session = self.client.session
        session["carrito"] = {str(self.producto.id): 1}
        session.save()

        resp_cart = self.client.get(reverse("carrito"))
        self.assertEqual(resp_cart.status_code, 200)
        self.assertContains(resp_cart, "GOcuotas")
        self.assertContains(resp_cart, "Hasta 4 cuotas sin interés con débito")
        self.assertContains(resp_cart, 'value="gocuotas"')
        self.assertEqual(resp_cart.context["cuota_gocuotas"], Decimal("5000"))

        # 2. Verificar retorno fallido (url_failure) restaura productos al carrito
        pedido_fallido = Pedido.objects.create(
            nombre="Elena",
            apellido="Ruiz",
            email="elena@test.com",
            telefono="2618887766",
            metodo_pago=Pedido.MetodoPago.GOCUOTAS,
            subtotal=Decimal("20000.00"),
            total=Decimal("20000.00"),
            estado=Pedido.Estado.PENDIENTE,
        )
        ItemPedido.objects.create(
            pedido=pedido_fallido,
            producto=self.producto,
            cantidad=1,
        )
        session = self.client.session
        session["carrito"] = {}
        session.save()

        resp_fail = self.client.get(
            reverse("gocuotas_retorno_fallido"),
            {"pedido_id": str(pedido_fallido.id)},
        )
        self.assertEqual(resp_fail.status_code, 200)
        self.assertContains(resp_fail, "El pago no pudo completarse")
        self.assertEqual(self.client.session.get("carrito"), {str(self.producto.id): 1})

        # 3. Verificar retorno exitoso (url_success) valida contra API antes de marcar PAGADO
        with override_settings(
            GOCUOTAS_ENV="sandbox",
            GOCUOTAS_EMAIL="sucursal@vitale.com",
            GOCUOTAS_SANDBOX_API_KEY="sb_key",
        ), patch("pedidos.services.whatsapp.enviar_alerta_venta_whatsapp"), patch(
            "services.gocuotas.GoCuotasService.buscar_orden_por_referencia",
            return_value={"id": 445566, "status": "approved", "amount_in_cents": 2000000},
        ):
            resp_succ = self.client.get(
                reverse("gocuotas_retorno_exitoso"),
                {"pedido_id": str(pedido_fallido.id)},
            )
            self.assertEqual(resp_succ.status_code, 200)
            pedido_fallido.refresh_from_db()
            self.assertEqual(pedido_fallido.estado, Pedido.Estado.PAGADO)
            self.assertEqual(pedido_fallido.gocuotas_order_id, "445566")


class MercadoPagoWebhooks5EventosYFirmaTests(TestCase):
    """
    Tests unitarios para:
    1. Validación criptográfica HMAC-SHA256 de `x-signature` y `x-request-id` con `MERCADOPAGO_WEBHOOK_SECRET`.
    2. Procesamiento idempotente de los 5 eventos de Checkout Pro:
       - `payment`
       - `topic_merchant_order_wh` / `merchant_order`
       - `stop_delivery_op_wh` (Alertas de fraude)
       - `topic_chargebacks_wh` (Contracargos)
       - `topic_claims_integration_wh` (Reclamos)
    3. Respuesta HTTP 200 OK ante eventos desconocidos.
    4. Bloqueo de la acción "Importar envío a MiCorreo" en Jazzmin ante alertas activas de fraude o contracargo.
    """

    WEBHOOK_SECRET = "whsec_test_fotografia_vitale_2026"

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.models import User

        cls.admin_user = User.objects.create_superuser(
            "admin_mp_wh", "admin_mp@vitale.com", "AdminPass123!"
        )
        cls.cat = Categoria.objects.get(slug="fotografia")
        cls.producto = Producto.objects.create(
            nombre="Lente Prime 35mm",
            categoria=cls.cat,
            precio=Decimal("30000.00"),
            stock=20,
            peso_gramos=500,
            alto_cm=12,
            ancho_cm=12,
            largo_cm=15,
            activo=True,
        )

    def _headers_firmados(self, data_id: str, req_id: str = "req-mp-001", ts: str = "1704908010"):
        from pedidos.services.mercadopago import generar_firma_hmac_mp

        v1 = generar_firma_hmac_mp(
            secret=self.WEBHOOK_SECRET,
            data_id=data_id,
            request_id=req_id,
            ts=ts,
        )
        return {
            "HTTP_X_SIGNATURE": f"ts={ts},v1={v1}",
            "HTTP_X_REQUEST_ID": req_id,
        }

    def _crear_pedido_base(self, email="comprador@vitale.com", estado=Pedido.Estado.PENDIENTE):
        pedido = Pedido.objects.create(
            nombre="Mariano",
            apellido="Torres",
            email=email,
            telefono="2614449988",
            calle="9 de Julio",
            numero="150",
            localidad="San Martín",
            provincia_codigo="M",
            codigo_postal="5570",
            metodo_pago=Pedido.MetodoPago.MERCADOPAGO,
            metodo_envio=Pedido.MetodoEnvio.CORREO_ARGENTINO,
            tipo_entrega=Pedido.TipoEntrega.DOMICILIO,
            subtotal=Decimal("30000.00"),
            costo_envio=Decimal("5000.00"),
            total=Decimal("35000.00"),
            estado=estado,
        )
        ItemPedido.objects.create(
            pedido=pedido,
            producto=self.producto,
            nombre_producto=self.producto.nombre,
            precio_unitario=self.producto.precio,
            cantidad=1,
        )
        return pedido

    def test_validacion_firma_hmac_sha256_valida_alfanumerica_e_invalida(self):
        import json
        from django.test import override_settings
        from django.urls import reverse

        url_wh = reverse("webhook_mercadopago")

        with override_settings(MERCADOPAGO_WEBHOOK_SECRET=self.WEBHOOK_SECRET):
            # 1. Sin header x-signature -> 401
            r_sin = self.client.post(
                f"{url_wh}?data.id=12345",
                data=json.dumps({"type": "custom_topic", "data": {"id": "12345"}}),
                content_type="application/json",
            )
            self.assertEqual(r_sin.status_code, 401)

            # 2. Con firma adulterada -> 401
            r_falsa = self.client.post(
                f"{url_wh}?data.id=12345",
                data=json.dumps({"type": "custom_topic", "data": {"id": "12345"}}),
                content_type="application/json",
                HTTP_X_SIGNATURE="ts=1704908010,v1=0000000000000000000000000000000000000000000000000000000000000000",
                HTTP_X_REQUEST_ID="req-fake",
            )
            self.assertEqual(r_falsa.status_code, 401)

            # 3. Con data.id alfanumérico en MAYÚSCULAS en query string -> firma en minúsculas válida (200 OK)
            alphanum_id = "ORD01JQ4S4KY8HWQ6NA5PX"
            headers = self._headers_firmados(data_id=alphanum_id.lower(), req_id="req-alpha-99")
            r_valida = self.client.post(
                f"{url_wh}?data.id={alphanum_id}",
                data=json.dumps({"type": "evento_desconocido", "data": {"id": alphanum_id}}),
                content_type="application/json",
                **headers,
            )
            self.assertEqual(r_valida.status_code, 200)
            self.assertEqual(r_valida.json()["status"], "ignored")

    def test_evento_1_payment_y_evento_2_merchant_order_idempotentes(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse

        url_wh = reverse("webhook_mercadopago")
        pedido_1 = self._crear_pedido_base(email="p1@vitale.com")
        pedido_2 = self._crear_pedido_base(email="p2@vitale.com")
        stock_antes = self.producto.stock

        with override_settings(MERCADOPAGO_WEBHOOK_SECRET=self.WEBHOOK_SECRET), patch(
            "pedidos.services.whatsapp.enviar_alerta_venta_whatsapp"
        ):
            # --- Evento 1: payment (enviado dos veces para verificar idempotencia) ---
            with patch(
                "pedidos.services.mercadopago.consultar_pago_mp",
                return_value={
                    "id": "888001",
                    "status": "approved",
                    "status_detail": "accredited",
                    "transaction_amount": 35000.00,
                    "payment_type_id": "debit_card",
                    "external_reference": str(pedido_1.id),
                },
            ):
                headers_p1 = self._headers_firmados("888001")
                payload_p1 = json.dumps({"type": "payment", "action": "payment.created", "data": {"id": "888001"}})
                r1 = self.client.post(f"{url_wh}?data.id=888001", data=payload_p1, content_type="application/json", **headers_p1)
                r2 = self.client.post(f"{url_wh}?data.id=888001", data=payload_p1, content_type="application/json", **headers_p1)
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r2.status_code, 200)

                pedido_1.refresh_from_db()
                self.producto.refresh_from_db()
                self.assertEqual(pedido_1.estado, Pedido.Estado.PAGADO)
                self.assertEqual(self.producto.stock, stock_antes - 1)

            # --- Evento 2: topic_merchant_order_wh concilia pedido aún pendiente ---
            with patch(
                "pedidos.services.mercadopago.consultar_merchant_order_mp",
                return_value={
                    "id": 990022,
                    "order_status": "paid",
                    "external_reference": str(pedido_2.id),
                    "paid_amount": 35000.00,
                    "payments": [
                        {"id": 777111, "status": "approved", "transaction_amount": 35000.00}
                    ],
                },
            ):
                headers_mo = self._headers_firmados("990022")
                payload_mo = json.dumps(
                    {"type": "topic_merchant_order_wh", "action": "merchant_order.updated", "data": {"id": "990022"}}
                )
                r_mo = self.client.post(
                    f"{url_wh}?data.id=990022",
                    data=payload_mo,
                    content_type="application/json",
                    **headers_mo,
                )
                self.assertEqual(r_mo.status_code, 200)
                self.assertTrue(r_mo.json()["reconciled"])

                pedido_2.refresh_from_db()
                self.producto.refresh_from_db()
                self.assertEqual(pedido_2.estado, Pedido.Estado.PAGADO)
                self.assertEqual(self.producto.stock, stock_antes - 2)

    def test_eventos_3_fraude_4_contracargo_5_reclamo_y_evento_desconocido(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from django.urls import reverse
        from .models import EventoWebhookMP, Pago

        url_wh = reverse("webhook_mercadopago")

        ped_fraude = self._crear_pedido_base(email="fraude@test.com", estado=Pedido.Estado.PAGADO)
        Pago.objects.create(
            pedido=ped_fraude,
            mp_payment_id="PAY-FRAUDE-99",
            estado_mp=Pago.EstadoMP.APPROVED,
            monto=ped_fraude.total,
        )

        ped_cb = self._crear_pedido_base(email="cb@test.com", estado=Pedido.Estado.PAGADO)
        pago_cb = Pago.objects.create(
            pedido=ped_cb,
            mp_payment_id="PAY-CB-55",
            estado_mp=Pago.EstadoMP.APPROVED,
            monto=ped_cb.total,
        )

        ped_claim = self._crear_pedido_base(email="claim@test.com", estado=Pedido.Estado.PAGADO)
        Pago.objects.create(
            pedido=ped_claim,
            mp_payment_id="PAY-CLAIM-77",
            estado_mp=Pago.EstadoMP.APPROVED,
            monto=ped_claim.total,
        )

        with override_settings(MERCADOPAGO_WEBHOOK_SECRET=self.WEBHOOK_SECRET):
            # --- Evento 3: Alerta de fraude (stop_delivery_op_wh) ---
            h_fr = self._headers_firmados("PAY-FRAUDE-99")
            r_fr = self.client.post(
                f"{url_wh}?data.id=PAY-FRAUDE-99",
                data=json.dumps(
                    {
                        "type": "stop_delivery_op_wh",
                        "action": "created",
                        "data": {"id": "PAY-FRAUDE-99"},
                    }
                ),
                content_type="application/json",
                **h_fr,
            )
            self.assertEqual(r_fr.status_code, 200)
            ped_fraude.refresh_from_db()
            self.assertEqual(ped_fraude.alerta_mp, Pedido.AlertaMP.FRAUDE)
            self.assertTrue(ped_fraude.tiene_bloqueo_envio_mp)
            self.assertEqual(ped_fraude.mp_ultima_notificacion["alerta"], "fraude")

            # --- Evento 4: Contracargos (topic_chargebacks_wh) ---
            with patch(
                "pedidos.services.mercadopago.consultar_chargeback_mp",
                return_value={"id": "CB-1001", "payments": ["PAY-CB-55"], "amount": 35000.0},
            ):
                h_cb = self._headers_firmados("CB-1001")
                r_cb = self.client.post(
                    f"{url_wh}?data.id=CB-1001",
                    data=json.dumps(
                        {
                            "type": "topic_chargebacks_wh",
                            "action": "changed_case_status",
                            "data": {"id": "CB-1001", "payment_id": "PAY-CB-55"},
                        }
                    ),
                    content_type="application/json",
                    **h_cb,
                )
                self.assertEqual(r_cb.status_code, 200)
                ped_cb.refresh_from_db()
                pago_cb.refresh_from_db()
                self.assertEqual(ped_cb.alerta_mp, Pedido.AlertaMP.CONTRACARGO)
                self.assertTrue(ped_cb.tiene_bloqueo_envio_mp)
                self.assertEqual(pago_cb.estado_mp, Pago.EstadoMP.CHARGED_BACK)

            # --- Evento 5: Reclamos (topic_claims_integration_wh) ---
            with patch(
                "pedidos.services.mercadopago.consultar_claim_mp",
                return_value={"id": "CLM-2002", "resource": "payment", "resource_id": "PAY-CLAIM-77"},
            ):
                h_cl = self._headers_firmados("CLM-2002")
                r_cl = self.client.post(
                    f"{url_wh}?data.id=CLM-2002",
                    data=json.dumps(
                        {
                            "type": "topic_claims_integration_wh",
                            "action": "claim.opened",
                            "data": {"id": "CLM-2002"},
                        }
                    ),
                    content_type="application/json",
                    **h_cl,
                )
                self.assertEqual(r_cl.status_code, 200)
                ped_claim.refresh_from_db()
                self.assertEqual(ped_claim.alerta_mp, Pedido.AlertaMP.RECLAMO)
                self.assertFalse(ped_claim.tiene_bloqueo_envio_mp)

            # --- Evento desconocido -> siempre responde 200 OK ---
            h_unk = self._headers_firmados("SUB-999")
            r_unk = self.client.post(
                f"{url_wh}?data.id=SUB-999",
                data=json.dumps({"type": "point_integration_wh", "data": {"id": "SUB-999"}}),
                content_type="application/json",
                **h_unk,
            )
            self.assertEqual(r_unk.status_code, 200)
            self.assertEqual(r_unk.json()["status"], "ignored")
            self.assertTrue(EventoWebhookMP.objects.filter(evento_tipo="point_integration_wh").exists())

    def test_accion_jazzmin_importar_micorreo_bloquea_pedidos_con_fraude_o_contracargo(self):
        from datetime import timedelta
        from unittest.mock import MagicMock, patch
        from django.test import override_settings
        from django.urls import reverse
        from django.utils import timezone

        ped_fraude = self._crear_pedido_base(email="f@x.com", estado=Pedido.Estado.PAGADO)
        ped_fraude.alerta_mp = Pedido.AlertaMP.FRAUDE
        ped_fraude.save(update_fields=["alerta_mp"])

        ped_contracargo = self._crear_pedido_base(email="c@x.com", estado=Pedido.Estado.PAGADO)
        ped_contracargo.alerta_mp = Pedido.AlertaMP.CONTRACARGO
        ped_contracargo.save(update_fields=["alerta_mp"])

        ped_limpio = self._crear_pedido_base(email="ok@x.com", estado=Pedido.Estado.PAGADO)

        exp_futura = (timezone.localtime() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        r_tok = MagicMock(status_code=200, text="{}")
        r_tok.json.return_value = {"token": "jwt-ok", "expires": exp_futura}
        r_imp = MagicMock(status_code=200, text='{"shippingId":"SHIP-SAFE-1"}')
        r_imp.json.return_value = {"shippingId": "SHIP-SAFE-1"}

        self.client.force_login(self.admin_user)
        url_changelist = reverse("admin:pedidos_pedido_changelist")

        with override_settings(
            MICORREO_ENV="test",
            MICORREO_USER="u_test",
            MICORREO_PASSWORD="p_test",
        ), patch("services.micorreo.requests.post", side_effect=[r_tok, r_imp]) as mock_mc:
            resp = self.client.post(
                url_changelist,
                {
                    "action": "importar_envio_micorreo",
                    "_selected_action": [
                        str(ped_fraude.id),
                        str(ped_contracargo.id),
                        str(ped_limpio.id),
                    ],
                },
                follow=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "IMPORTACIÓN BLOQUEADA")
            # Solo 2 llamadas HTTP a MiCorreo: 1 POST /token + 1 POST /shipping/import (para ped_limpio)
            self.assertEqual(mock_mc.call_count, 2)

        ped_fraude.refresh_from_db()
        ped_contracargo.refresh_from_db()
        ped_limpio.refresh_from_db()

        self.assertFalse(ped_fraude.envio_importado_micorreo)
        self.assertFalse(ped_contracargo.envio_importado_micorreo)
        self.assertTrue(ped_limpio.envio_importado_micorreo)
        self.assertEqual(ped_limpio.tracking_number, "SHIP-SAFE-1")





