"""Comprobaciones comunes antes de aceptar un retiro de un formulario o del ERP."""
from decimal import Decimal
import re


BANCOS = ('pichincha', 'guayaquil', 'produbanco')


def importe_retiro(valor):
    """Importe positivo en centavos exactos, sin redondear los datos recibidos."""
    texto = str(valor).strip().replace(',', '.')
    # La columna monto tiene 30 caracteres, incluidos el punto y los centavos.
    if not re.fullmatch(r'(?:[0-9]{1,27}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})', texto):
        return None
    importe = Decimal(texto)
    return importe if importe > 0 else None


def codigo_presente(valor):
    return isinstance(valor, str) and valor.strip().casefold() not in {
        '', 'none', 'null', 'undefined', 'nan', 'n/a'
    }


def error_datos_retiro(banco, monto, codigo_recibido, clave_retiro, clave_envio, bancos_activos):
    """Solo devuelve motivos de rechazo, nunca valores de códigos o datos personales."""
    errores = []
    if banco not in BANCOS:
        errores.append('Selecciona un banco válido.')
    elif not bancos_activos.get(banco, True):
        errores.append(f'El banco {banco.capitalize()} se encuentra temporalmente fuera de servicio.')
    if importe_retiro(monto) is None:
        errores.append('Ingresa un monto mayor a cero con hasta dos decimales.')
    if banco in ('pichincha', 'produbanco') and not codigo_presente(codigo_recibido):
        errores.append(f'Falta el código de {banco.capitalize()}.')
    if banco == 'guayaquil':
        if not codigo_presente(clave_envio):
            errores.append('Falta el código de envío de Guayaquil.')
        if not codigo_presente(clave_retiro):
            errores.append('Falta el código de retiro de Guayaquil.')
    return ' '.join(errores) or None
