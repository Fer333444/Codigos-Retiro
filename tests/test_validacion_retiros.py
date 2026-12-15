"""Envíos y reintentos con usuarios ficticios, directorio temporal y avisos simulados."""
import copy
from datetime import datetime
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch

import test_fichas_clientes as base


def setUpModule():
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


class ValidacionRetirosTest(unittest.TestCase):
    login = base.AplicacionTest.login

    def simular(self, nombre, **opciones):
        parche = patch.object(self.erp, nombre, **opciones)
        valor = parche.start()
        self.addCleanup(parche.stop)
        return valor

    def setUp(self):
        base.AplicacionTest.setUp(self)
        self.erp = base.erp
        with self.client.session_transaction() as sesion:
            sesion.clear()
        self.erp.registros = []
        self.erp.enlaces_db = {u: {'usuario': u, 'grupo': 'grupo'} for u in ('ana', 'beto')}
        self.erp.sistema_config = {'auto_asignar': False, 'bancos_activos': {}}
        self.reloj = self.simular('hora_ecuador', return_value=datetime(2026, 12, 14, 19, 55, 36))
        self.guardar = self.simular('guardar_datos', return_value=True)
        self.simular('obtener_jefes_con_telegram', return_value=[{'telegram_id': 'destino-simulado'}])
        self.aviso = self.simular('disparar_telegram_chat_id')
        self.asignacion = self.simular('disparar_alerta_telegram')
        self.descarga = self.simular('descargar_imagen_desde_url', return_value='comprobante.png')
        self.log = self.erp.guardar_log_seguridad
        self.valido = dict(banco='pichincha', monto='70', codigo_recibido='0012', usuarios_magis='ana')
        self.original = copy.deepcopy(self.erp.historial_pagos)

    def comprobar_rechazo(self, respuesta, estado=400, api=False):
        self.assertEqual(respuesta.status_code, estado)
        texto = respuesta.get_data(as_text=True)
        if api:
            self.assertIn('error', respuesta.json)
        else:
            self.assertIn('No se pudo registrar tu retiro', texto)
            self.assertIn('Volver a intentar', texto)
        self.assertNotIn('RETIRO_COMPLETADO', texto)
        self.assertNotIn('ticketRecibo', texto)
        self.assertNotIn('Datos enviados correctamente', texto)
        self.assertEqual(self.erp.registros, [])
        self.assertEqual(self.original, self.erp.historial_pagos)
        self.aviso.assert_not_called()
        self.asignacion.assert_not_called()
        self.descarga.assert_not_called()
        self.assertEqual(self.log.call_count, 1)
        self.assertEqual(self.log.call_args.args[1], 'Retiro rechazado')
        self.assertNotIn('0012', self.log.call_args.args[2])
        self.assertNotIn('Sin detalles', self.log.call_args.args[2])
        self.log.reset_mock()
        with self.client.session_transaction() as sesion:
            self.assertNotIn('recibo_retiro', sesion)

    def test_vacio_antes_del_cierre_y_reintento_con_foto(self):
        respuesta = self.client.post('/retiro/ana')
        self.comprobar_rechazo(respuesta)
        self.assertIn('banco válido', respuesta.get_data(as_text=True))
        self.assertIn('monto mayor a cero', respuesta.get_data(as_text=True))
        self.guardar.assert_not_called()
        self.reloj.return_value = datetime(2026, 12, 14, 19, 56, 16)
        datos = dict(self.valido, comprobante=(BytesIO(b'prueba'), 'foto.jpg'),
                     codigo_recibido='001234', campos_manuales='')
        resultado = self.client.post('/retiro/ana', data=datos, follow_redirects=True)
        self.assertEqual(resultado.status_code, 200)
        self.assertIn('ticketRecibo', resultado.get_data(as_text=True))
        self.assertEqual(len(self.erp.registros), 1)
        retiro = self.erp.registros[0]
        self.assertEqual((retiro['banco'], retiro['monto']), ('pichincha', '70.00'))
        self.assertEqual(retiro['detalles']['codigo_pichincha'], '001234')
        self.guardar.assert_called_once()
        self.aviso.assert_called_once()

    def test_monto_invalido_banco_desconocido_o_inactivo_en_todas_las_vistas(self):
        self.erp.sistema_config['bancos_activos']['guayaquil'] = False
        for ruta in ('/retiro/ana', '/retiro_grupo/grupo', '/widget_retiro', '/pruebas/widget_retiro'):
            for monto in ('', '0', '-70', '0.001', 'NaN', 'Infinity', 'abc', '1e9', '9' * 31):
                with self.subTest(ruta=ruta, monto=monto):
                    self.comprobar_rechazo(self.client.post(ruta, data=dict(self.valido, monto=monto)))
            for banco in ('', 'None', 'desconocido', 'guayaquil'):
                with self.subTest(ruta=ruta, banco=banco):
                    r = self.client.post(ruta, data=dict(self.valido, banco=banco))
                    self.comprobar_rechazo(r, 403 if banco == 'guayaquil' else 400)
        self.guardar.assert_not_called()

    def test_foto_no_sustituye_claves_y_no_se_guarda_si_faltan(self):
        for banco, campos in [('pichincha', {}), ('produbanco', {'codigo_recibido': '   '}),
                              ('guayaquil', {'clave_envio': '0012'}),
                              ('guayaquil', {'clave_retiro': '0012', 'clave_envio': 'None'})]:
            data = dict(banco=banco, monto='15', comprobante=(BytesIO(b'x'), 'rechazada.png'),
                        campos_manuales='', **campos)
            self.comprobar_rechazo(self.client.post('/retiro/ana', data=data))
        self.assertFalse(list(Path(self.tmp.name).glob('*.png')))
        self.guardar.assert_not_called()

    def test_grupo_montos_positivos_y_suma_exacta(self):
        self.comprobar_rechazo(self.client.post('/retiro_grupo/grupo'))
        datos = dict(self.valido, usuarios_magis=['ana', 'beto'], monto='0.30')
        for partes in (('0.31', '-0.01'), ('0', '0.30'), ('0.20', '0.20'), ('0.299', '0.001')):
            datos.update(monto_usuario_ana=partes[0], monto_usuario_beto=partes[1])
            self.comprobar_rechazo(self.client.post('/retiro_grupo/grupo', data=datos))
        self.guardar.assert_not_called()
        datos.update(monto_usuario_ana='0.10', monto_usuario_beto='0.20')
        self.assertEqual(self.client.post('/retiro_grupo/grupo', data=datos).status_code, 302)
        self.assertEqual(self.erp.registros[0]['monto'], '0.30')

    def test_widget_preserva_referencia_y_solo_avisa_al_erp_si_es_valido(self):
        datos = dict(banco='guayaquil', monto='10,50', clave_envio='0012',
                     referencia_externa='prueba-erp', cliente_externo='ana')
        r = self.client.post('/widget_retiro', data=datos)
        self.comprobar_rechazo(r)
        self.assertIn('value="prueba-erp"', r.get_data(as_text=True))
        self.guardar.assert_not_called()
        datos['clave_retiro'] = '0056'
        r = self.client.post('/widget_retiro', data=datos)
        self.assertIn('RETIRO_COMPLETADO', r.get_data(as_text=True))
        self.assertEqual(self.erp.registros[0]['monto'], '10.50')
        self.assertEqual(self.erp.registros[0]['referencia_externa'], 'prueba-erp')
        self.assertEqual(self.erp.registros[0]['detalles']['guayaquil_retiro'], '0056')

    def test_api_socio_no_descarga_imagen_invalida_ni_genera_una_operacion(self):
        ruta = '/api/v1/recibir_ticket_socio'
        ticket = dict(cfo_ticket_id='caso01', banco='Pichincha', usuario='ana',
                      monto=70, url_imagen='https://example.invalid/x.jpg')
        for codigo in (None, '', 'null', False, []):
            self.comprobar_rechazo(self.client.post(ruta, json=dict(ticket, codigo_pichincha=codigo)), api=True)
        self.guardar.assert_not_called()
        r = self.client.post(ruta, json=dict(ticket, codigo_pichincha='001234'))
        self.assertEqual(r.json, {'status': 'ok'})
        self.descarga.assert_called_once()
        self.guardar.assert_called_once()

    def test_guardado_fallido_no_genera_aviso_ni_comprobante(self):
        self.guardar.return_value = False
        self.comprobar_rechazo(self.client.post('/retiro/ana', data=self.valido), 503)
        self.comprobar_rechazo(self.client.post('/widget_retiro', data=self.valido), 503)
        self.assertEqual(self.guardar.call_count, 2)

    def test_no_se_repite_un_codigo_al_cambiar_el_formato_del_monto(self):
        self.client.post('/retiro/ana', data=self.valido, follow_redirects=True)
        r = self.client.post('/retiro/ana', data=dict(self.valido, monto='70,00'), follow_redirects=True)
        self.assertIn('No se puede duplicar', r.get_data(as_text=True))
        self.assertEqual(len(self.erp.registros), 1)
        self.guardar.assert_called_once()
        self.aviso.assert_called_once()

    def test_produbanco_admite_codigo_largo_y_conserva_ceros(self):
        datos = dict(self.valido, banco='produbanco', codigo_recibido='001234', cedula='0000000000')
        r = self.client.post('/retiro/ana', data=datos)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.erp.registros[0]['detalles']['codigo_pichincha'], '001234')

    def test_barrera_en_insercion_directa(self):
        with self.erp.app.test_request_context('/retiro/ana', method='POST'):
            trx, motivo = self.erp.insertar_registro_retiro(None, '', '', None, '', '', '', '', None, ['ana'])
        self.assertIsNone(trx)
        self.assertIn('banco', motivo)
        self.guardar.assert_not_called()
        self.aviso.assert_not_called()
        self.assertFalse(self.erp.registros)
