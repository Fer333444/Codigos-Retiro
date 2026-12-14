"""Revisión diaria en el servidor local y en una base SQL temporal."""
import copy
from datetime import datetime
import unittest
from unittest.mock import patch

from sqlalchemy.orm import sessionmaker

import test_fichas_clientes as base
from revision_cobradores import revision_del_dia


def setUpModule():
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


def cobro(numero, **extra):
    registro = base.registro(numero, 'ClienteConfidencial')
    registro.update(asignado_a='jenny', celular='0999988899', monto='20.00',
                    historial=['[09/10/2026 12:15] ✅ Retirado en CAJA 1 por Jenny'])
    registro.update(extra)
    return registro


class RevisionTest(unittest.TestCase):
    login = base.AplicacionTest.login
    ruta = '/revision-cobradores'

    def setUp(self):
        base.AplicacionTest.setUp(self)
        self.erp = base.erp
        self.erp.usuarios_db.update({
            'guillermo': dict(rol='recaudador', estado='Activo', nombre='Willy',
                              permisos=['ver_retiros', 'procesar_retiros']),
            'willy': dict(rol='recaudador', estado='Activo', nombre='Willy', permisos=[]),
            'jenny': dict(rol='cobrador', estado='Activo', nombre='Jenny', permisos=[]),
        })
        self.erp.registros = [
            cobro(1, fecha='08/10/2026 20:00', liquidado=True),
            cobro(2, celular='Pago Manual'),
            cobro(3, banco='Banco de prueba', estado='fallido'),
            cobro(4, banco='Guayaquil', asignado_a='guillermo', monto='7.50'),
            cobro(5, banco='Produbanco', monto='6.50', historial=[
                '[09/10/2026 13:00] ✅ Retirado en CAJA 2 por Jenny',
                '[09/10/2026 14:50] ⚠️ Abono parcial de $13.5 vía Efectivo. Queda debiendo $6.5.',
            ]),
            cobro(6, historial=['[08/10/2026 23:59] ✅ Retirado en CAJA 1 por Jenny',
                                '[09/10/2026 10:30] 💼 Liquidado vía Efectivo por Recaudador.']),
            cobro(7, estado='activo'), cobro(8, es_prueba=True), cobro(9, estado='papelera'),
            cobro(10, celular='Pago Manual', historial=['Pago de deuda']),
        ]
        self.erp.guardar_datos()
        self.login('guillermo')
        reloj = patch.object(self.erp, 'hora_ecuador', return_value=datetime(2026, 10, 9, 23, 59, 59))
        self.ahora = reloj.start()
        self.addCleanup(reloj.stop)

    def comprobar_contenido(self):
        respuesta = self.client.get(self.ruta)
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.cache_control.no_store)
        html = respuesta.get_data(as_text=True)
        self.assertIn('data-cierre="1000"', html)
        self.assertEqual(html.count('<tr><td>'), 4)
        self.assertEqual(html.count('alt="Pichincha"'), 2)
        self.assertIn('alt="Guayaquil"', html)
        self.assertIn('alt="Produbanco"', html)
        self.assertIn('3 códigos', html)
        self.assertIn('1 código', html)
        self.assertIn('$60.00', html)
        self.assertIn('$7.50', html)
        self.assertNotIn('$6.50', html)
        for dato in ('ClienteConfidencial', 'COD-', '0999988899', 'CAJA 1', 'Banco de prueba'):
            self.assertNotIn(dato, html)

    def test_conteo_no_escribe_ni_modifica_cajas(self):
        self.patch_hooks.stop()
        estado = copy.deepcopy((self.erp.registros, self.erp.historial_pagos))
        with patch.object(self.erp, 'guardar_datos') as guardar:
            self.comprobar_contenido()
            for archivo in ('pichincha.svg', 'guayaquil.svg', 'produbanco.png'):
                ruta = '/static/bancos/' + archivo
                self.assertIn(f'src="{ruta}"', self.client.get(self.ruta + '?parcial=1').get_data(as_text=True))
                with self.client.get(ruta) as logo:
                    self.assertEqual(logo.status_code, 200)
                    self.assertTrue(logo.mimetype.startswith('image/'))
            guardar.assert_not_called()
        self.assertEqual((self.erp.registros, self.erp.historial_pagos), estado)

    def test_consulta_sql_y_permiso_actual(self):
        sql = sessionmaker(bind=self.motor)
        self.erp.DBUsuario.__table__.create(self.motor)
        self.erp.DBRegistro.__table__.create(self.motor)
        with sql.begin() as db:
            for cuenta, datos in self.erp.usuarios_db.items():
                db.add(self.erp.DBUsuario(username=cuenta, **datos))
            db.add_all(self.erp.DBRegistro(**r) for r in self.erp.registros)
        self.erp.registros = []
        with patch.object(self.erp, 'SessionLocal', sql):
            self.comprobar_contenido()
            with sql.begin() as db:
                db.get(self.erp.DBUsuario, 'guillermo').estado = 'Inactivo'
            self.assertEqual(self.client.get(self.ruta + '?parcial=1').status_code, 403)

    def test_cambio_de_dia_sin_perder_historial(self):
        original = copy.deepcopy(self.erp.registros)
        self.ahora.return_value = datetime(2026, 10, 10)
        html = self.client.get(self.ruta + '?parcial=1').get_data(as_text=True)
        self.assertIn('data-dia="2026-10-10"', html)
        self.assertNotIn('<table', html)
        self.assertEqual(html.count('0 códigos'), 4)
        self.assertEqual(html.count('$0.00'), 4)
        self.assertEqual(original, self.erp.registros)
        self.erp.registros.append(cobro(11, historial=['[10/10/2026 00:00] ✅ Retirado en CAJA 1 por Jenny']))
        html = self.client.get(self.ruta + '?parcial=1').get_data(as_text=True)
        self.assertEqual(html.count('<tr><td>'), 1)

    def test_cuenta_y_rol_aun_con_sesion_previa(self):
        for cuenta in ('supremo', 'reportes', 'willy', 'cobrador'):
            self.login(cuenta)
            for sufijo in ('', '?parcial=1'):
                self.assertEqual(self.client.get(self.ruta + sufijo).status_code, 403)
        self.login('guillermo', 'pruebas')
        self.assertEqual(self.client.get(self.ruta).status_code, 403)
        self.login('guillermo')
        self.erp.usuarios_db['guillermo']['rol'] = 'cobrador'
        self.erp.guardar_datos()
        self.assertEqual(self.client.get(self.ruta).status_code, 403)

    def test_menu_de_willy(self):
        for url in ('/admin', '/trabajador/guillermo'):
            html = self.client.get(url).get_data(as_text=True)
            self.assertIn('data-menu-caidos', html)
            self.assertIn('data-menu-revision', html)
            self.assertLess(html.index('data-menu-caidos'), html.index('data-menu-revision'))
        self.login('supremo')
        self.assertNotIn('data-menu-revision', self.client.get('/admin').get_data(as_text=True))

    def test_id_repetido_cuentas_distintas_y_banco_adicional(self):
        usuarios = {'a': {'nombre': 'Mismo'}, 'b': {'nombre': 'Mismo'}}
        registros = [cobro(1, asignado_a='a'), cobro(1, asignado_a='a'),
                     cobro(2, asignado_a='b', banco='Otro', monto='3,45')]
        grupos = revision_del_dia(registros, usuarios, datetime(2026, 10, 9).date())
        self.assertEqual([g['total'] for g in grupos], ['$20.00', '$3.45'])
        self.assertEqual(grupos[1]['filas'][0]['banco'], 'Otro')
