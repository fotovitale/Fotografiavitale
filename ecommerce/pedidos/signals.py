"""
Señales automáticas de `pedidos`:
Dispara la importación segura a Correo Argentino (MiCorreo) mediante
`transaction.on_commit(...)` cada vez que un Pago pasa a `approved` o un
Pedido pasa a `pagado` (ya sea desde Admin o vía webhook de Mercado Pago / GOcuotas).
"""
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from services.micorreo import importar_envio_micorreo_seguro
from .models import Pago, Pedido


def _programar_importacion_micorreo(pedido_id: int) -> None:
    transaction.on_commit(
        lambda pid=pedido_id: importar_envio_micorreo_seguro(pid, solo_si_credenciales=True)
    )


@receiver(post_save, sender=Pedido, dispatch_uid="pedidos_auto_importar_micorreo_pedido")
def auto_importar_micorreo_al_pagar_pedido(sender, instance: Pedido, update_fields=None, **kwargs):
    if update_fields is not None and "estado" not in update_fields:
        return
    if (
        instance.estado == Pedido.Estado.PAGADO
        and instance.metodo_envio == Pedido.MetodoEnvio.CORREO_ARGENTINO
        and not instance.envio_importado_micorreo
        and not instance.tracking_number
        and not instance.tiene_bloqueo_envio_mp
    ):
        _programar_importacion_micorreo(instance.pk)


@receiver(post_save, sender=Pago, dispatch_uid="pedidos_auto_importar_micorreo_pago")
def auto_importar_micorreo_al_aprobar_pago(sender, instance: Pago, **kwargs):
    if instance.estado_mp == Pago.EstadoMP.APPROVED and instance.pedido_id:
        _programar_importacion_micorreo(instance.pedido_id)
