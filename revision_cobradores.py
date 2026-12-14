"""Revisión diaria, sin exponer códigos bancarios ni datos del cliente."""
from decimal import Decimal
import re

from reportes_diarios import es_prueba, importe


_RETIRO = re.compile(r'^\[(\d{2}/\d{2}/\d{4} \d{2}:\d{2})\]\s*(?:✅\s*)?Retirado en ', re.I)
_ABONO_CAJA = re.compile(
    r'^\[[^]]+\] ⚠️ Abono parcial de \$([\d.,]+) vía .+\. Queda debiendo \$[\d.,]+\.$'
)
_BANCOS = {
    'pichincha': 'Pichincha',
    'guayaquil': 'Guayaquil',
    'produbanco': 'Produbanco',
}


def fecha_cobro(registro):
    """El día del retiro puede diferir del día en que el cliente envió el código."""
    for evento in reversed(registro.get('historial') or []):
        encontrado = _RETIRO.match(str(evento))
        if encontrado:
            return encontrado[1]
    # Los primeros registros solo anotaban la hora del cobro en el historial.
    return str(registro.get('fecha') or '')


def monto_retirado(registro):
    # Al liquidar parcialmente la caja, el campo monto guarda solo el saldo.
    monto = importe(registro.get('monto'))
    if monto is None:
        return None
    for evento in registro.get('historial') or []:
        abono = _ABONO_CAJA.match(str(evento))
        if abono:
            valor = importe(abono[1])
            if valor is None:
                return None
            monto += valor
    return monto


def dinero(monto):
    return f'${monto:,.2f}' if monto is not None else 'Por revisar'


def revision_del_dia(registros, usuarios, dia):
    """Una fila por retiro, agrupada por cuenta y nunca por nombre visible."""
    nombres = {usuario: info.get('nombre') or usuario for usuario, info in usuarios.items()}
    grupos = {
        usuario: [] for usuario, info in usuarios.items()
        if info.get('estado', 'Activo') == 'Activo'
        and (info.get('rol') == 'cobrador' or 'procesar_retiros' in (info.get('permisos') or []))
    }
    marca = dia.strftime('%d/%m/%Y')
    vistos = set()
    for r in registros:
        if r.get('estado') != 'retirado' or es_prueba(r):
            continue
        # Los pagos alternativos de deudas se guardan como retirados, pero no son códigos.
        if r.get('celular') == 'Pago Manual' and not any(
            'Retirado en ' in str(e) for e in (r.get('historial') or [])
        ):
            continue
        fecha = fecha_cobro(r)
        if fecha[:10] != marca:
            continue
        if r.get('id') is not None:
            clave = str(r['id'])
            if clave in vistos:
                continue
            vistos.add(clave)
        cuenta = (r.get('asignado_a') or '').strip().lower()
        banco = str(r.get('banco') or '').strip()
        clave_banco = banco.casefold().removeprefix('banco ').removeprefix('del ')
        grupos.setdefault(cuenta, []).append((
            fecha[11:16], _BANCOS.get(clave_banco, banco or 'Sin banco'),
            clave_banco if clave_banco in _BANCOS else 'otro', monto_retirado(r)
        ))

    resultado = []
    for cuenta, retiros in grupos.items():
        retiros.sort(key=lambda fila: fila[0])
        montos = [fila[3] for fila in retiros]
        total = sum(montos, Decimal(0)) if None not in montos else None
        resultado.append({
            'cuenta': cuenta,
            'nombre': nombres.get(cuenta, cuenta or 'Sin asignar'),
            'filas': [{'banco': banco, 'logo': logo, 'monto': dinero(monto)}
                      for _, banco, logo, monto in retiros],
            'total': dinero(total),
        })
    # Quienes tuvieron actividad primero. Las demás tarjetas permanecen en cero.
    return sorted(resultado, key=lambda grupo: not grupo['filas'])
