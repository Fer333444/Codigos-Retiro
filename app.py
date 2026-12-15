import os
import random
import re
import string
import csv
import io
import json
import html as html_lib
import base64
import time
import math
import threading
import traceback
import shutil
import copy
import secrets
import tempfile
import httpx
import requests
from pywebpush import webpush, WebPushException
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_from_directory, Blueprint, has_request_context, Response, abort, g
from revision_cobradores import revision_del_dia
from validacion_retiros import error_datos_retiro, importe_retiro
from fichas_clientes import (AlmacenFichas, ConflictoFicha, PERMISO_FICHAS,
                            crear_catalogo, identidades_nuevas, coincide_busqueda)
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import create_engine, Column, String, BigInteger, Boolean, JSON, Text, Float
from sqlalchemy.orm import declarative_base, sessionmaker

# --- CONFIGURACIÓN DE INTELIGENCIA ARTIFICIAL ---
from openai import OpenAI
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY") 
openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# --- CONFIGURACIÓN DE NOTIFICACIONES PUSH (VAPID) ---
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL:
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    engine = create_engine(DATABASE_URL, echo=False)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base = declarative_base()
else:
    engine = None
    SessionLocal = None
    Base = declarative_base()

VAPID_CLAIMS = {"sub": "mailto:contenido2025yt@gmail.com"}

WEBHOOK_SOCIO_URL = os.environ.get('WEBHOOK_SOCIO_URL', 'https://api-socio.com/api/v1/webhooks/codigos-retiro')
WEBHOOK_SOCIO_API_KEY = os.environ.get('WEBHOOK_SOCIO_API_KEY', 'LaClaveSecretaQueElijamos123')
SOCIO_URL_FERCHO = os.environ.get('SOCIO_URL_FERCHO', '')
FERCHO_WEBHOOK_URL = SOCIO_URL_FERCHO or 'https://whatsapp-registros-diarios.onrender.com/api/v1/webhooks/retiros'

app = Flask(__name__)
app.secret_key = "flujo_secreto_123"
app.permanent_session_lifetime = timedelta(days=365)

# ==========================================
# 💾 SISTEMA DE DISCO DURO PERSISTENTE 💾
# ==========================================
# Si el código detecta que está en Render, guarda JSON y FOTOS en el disco blindado (/var/data)
if os.path.exists('/var/data'):
    DATA_FILE = '/var/data/base_datos_erp.json'
    STAGING_DATA_FILE = '/var/data/registros_pruebas.json'
    STAGING_USERS_FILE = '/var/data/usuarios_pruebas.json'
    STAGING_COBRADORES_FILE = '/var/data/cobradores_pruebas.json'
    UPLOAD_FOLDER = '/var/data/uploads'
else:
    DATA_FILE = 'base_datos_local.json'
    STAGING_DATA_FILE = 'registros_pruebas.json'
    STAGING_USERS_FILE = 'usuarios_pruebas.json'
    STAGING_COBRADORES_FILE = 'cobradores_pruebas.json'
    UPLOAD_FOLDER = 'static/uploads'

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True) # Construye la bóveda de fotos si no existe

def es_entorno_staging():
    if not has_request_context():
        return False
    return request.path.startswith('/pruebas')

@app.context_processor
def inject_entorno():
    # Retorna True si la URL actual empieza con /pruebas
    consultar, editar = permisos_fichas()
    return dict(entorno_staging=es_entorno_staging(),
                puede_revisar_cobradores=puede_revisar_cobradores(),
                puede_consultar_fichas=consultar, puede_editar_fichas=editar)

@app.template_filter('clave_cliente')
def filtro_clave_cliente(usuario):
    return normalizar_clave_cliente(usuario)

def normalizar_clave_cliente(texto):
    """Extrae el nombre del cliente desde distintos formatos de usuario en registros."""
    t = (texto or '').lower().strip()
    if '🔴 [prueba]' in t:
        t = t.replace('🔴 [prueba] ', '').replace('🔴 [prueba]', '').strip()
        if ' - ' in t:
            t = t.split(' - ', 1)[1].strip()
    if t.startswith('widget - '):
        t = t[9:].strip()
    if t.startswith('fercho - '):
        t = t[9:].strip()
    return t

def obtener_claves_clientes_con_deuda_firme(regs):
    """Clientes con deuda firme activa (fallido o expirado). Solo informativo."""
    claves = set()
    for r in regs:
        if r.get('estado') in ('fallido', 'expirado', ESTADO_PENDIENTE_CRUCE):
            clave = normalizar_clave_cliente(r.get('usuario', ''))
            if clave:
                claves.add(clave)
    return claves

def cliente_tiene_deuda_firme(nombre_o_usuario, regs):
    clave = normalizar_clave_cliente(nombre_o_usuario)
    if not clave:
        return False
    return clave in obtener_claves_clientes_con_deuda_firme(regs)

def render_widget_postmessage_exito(monto, str_imagenes, transaccion_id=None, referencia_externa=None):
    """Respuesta iframe: siempre notifica al ERP padre tras guardar exitosamente."""
    url_comprobante = None
    if str_imagenes:
        primera_imagen = str(str_imagenes).split(',')[0].strip()
        if primera_imagen:
            url_comprobante = request.host_url.rstrip('/') + url_for('ver_imagen', filename=primera_imagen)

    payload = {
        'tipo': 'RETIRO_COMPLETADO',
        'monto': monto,
        'url': url_comprobante,
    }
    if transaccion_id:
        payload['transaccion_id'] = transaccion_id
    if referencia_externa:
        payload['referencia_externa'] = referencia_externa

    script = f'<script>window.parent.postMessage({json.dumps(payload, ensure_ascii=False)}, "*");</script>'
    return Response(script, mimetype='text/html')

# ==========================================
# 📸 RUTA MÁGICA PARA LEER LAS FOTOS DEL DISCO
# ==========================================
@app.route('/ver_imagen/<filename>')
def ver_imagen(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

# --- Variables Globales ---
registros = []
registros_pruebas = []
usuarios_db = {}
usuarios_pruebas = {}
cobradores_pruebas = {}
sistema_config = {'auto_asignar': False}
enlaces_db = {}
grupos_creados = [] 
liquidaciones_db = {}
ubicaciones_cobradores = {}
historial_pagos = []
suscripciones_push = {}


class DBUsuario(Base):
    __tablename__ = 'usuarios'

    username = Column(String(100), primary_key=True)
    password = Column(String(255), nullable=False, default='')
    rol = Column(String(50), nullable=False, default='cobrador')
    nombre = Column(String(150), nullable=True)
    apellido = Column(String(150), nullable=True)
    email = Column(String(255), nullable=True)
    estado = Column(String(50), nullable=True, default='Activo')
    disponible = Column(Boolean, nullable=False, default=True)
    auto_asignable = Column(Boolean, nullable=False, default=False)
    telegram_id = Column(String(50), nullable=True)
    permisos = Column(JSON, nullable=True, default=list)


class DBRegistro(Base):
    __tablename__ = 'registros'

    id = Column(BigInteger, primary_key=True)
    transaccion_id = Column(String(100), nullable=True)
    fecha = Column(String(30), nullable=True)
    banco = Column(String(80), nullable=True)
    celular = Column(String(50), nullable=True)
    cedula = Column(String(30), nullable=True)
    monto = Column(String(30), nullable=True)
    saldo_disponible = Column(Float, nullable=True)
    usuario = Column(String(255), nullable=True)
    hora_limite = Column(String(30), nullable=True)
    expira_timestamp = Column(Float, nullable=True)
    timestamp_creacion = Column(Float, nullable=True)
    detalles = Column(JSON, nullable=True)
    imagen = Column(Text, nullable=True)
    minutos_demora = Column(Float, default=0.0)
    banco_real_retiro = Column(String, nullable=True)
    motivo_fallo = Column(String, nullable=True)
    imagen_fallo = Column(String, nullable=True)
    asignado_a = Column(String(100), nullable=True)
    asignacion_estado = Column(String(50), nullable=True)
    estado = Column(String(50), nullable=True)
    historial = Column(JSON, nullable=True, default=list)
    liquidado = Column(Boolean, nullable=False, default=False)
    referencia_externa = Column(String(255), nullable=True)
    origen_socio = Column(String(50), nullable=True)
    es_prueba = Column(Boolean, nullable=True, default=False)
    codigo_prueba = Column(Boolean, nullable=True, default=False)
    alerta_deuda_firme = Column(Boolean, nullable=True, default=False)
    entorno_staging = Column(Boolean, nullable=True, default=False)
    notificado_deuda_1dia = Column(Boolean, nullable=True, default=False)
    notificado_vencimiento_10m = Column(Boolean, nullable=True, default=False)
    rescate_45m_activado = Column(Boolean, nullable=True, default=False)
    clientes_ficha = Column(JSON, nullable=True)


class DBEnlace(Base):
    __tablename__ = 'enlaces'

    token = Column(String(120), primary_key=True)
    usuario = Column(String(100), nullable=True)
    fecha = Column(String(30), nullable=True)
    grupo = Column(String(120), nullable=True, default='General')


class DBMiscelaneo(Base):
    __tablename__ = 'miscelaneo'

    clave = Column(String(100), primary_key=True)
    valor = Column(JSON, nullable=True)


if engine is not None:
    Base.metadata.create_all(engine)

    def _sincronizar_columnas_registros():
        """Añade columnas del ORM que no existían en tablas creadas por migraciones anteriores."""
        from sqlalchemy import inspect, text
        inspector = inspect(engine)
        tablas = inspector.get_table_names()

        if 'registros' in tablas:
            existentes = {col['name'] for col in inspector.get_columns('registros')}
            pendientes = {
                'clientes_ficha': 'JSON',
                'saldo_disponible': 'DOUBLE PRECISION',
                'minutos_demora': 'DOUBLE PRECISION DEFAULT 0.0',
                'banco_real_retiro': 'VARCHAR',
                'motivo_fallo': 'VARCHAR',
                'imagen_fallo': 'VARCHAR',
                'notificado_vencimiento_10m': 'BOOLEAN DEFAULT FALSE',
                'rescate_45m_activado': 'BOOLEAN DEFAULT FALSE',
            }
            with engine.begin() as conn:
                for columna, tipo_sql in pendientes.items():
                    if columna not in existentes:
                        # PostgreSQL puede arrancar varios workers a la vez.
                        opcional = 'IF NOT EXISTS ' if engine.dialect.name == 'postgresql' else ''
                        conn.execute(text(f'ALTER TABLE registros ADD COLUMN {opcional}{columna} {tipo_sql}'))

        if 'usuarios' in tablas:
            existentes_u = {col['name'] for col in inspector.get_columns('usuarios')}
            pendientes_u = {
                'auto_asignable': 'BOOLEAN DEFAULT FALSE',
                'telegram_id': 'VARCHAR(50)',
            }
            with engine.begin() as conn:
                for columna, tipo_sql in pendientes_u.items():
                    if columna not in existentes_u:
                        conn.execute(text(f'ALTER TABLE usuarios ADD COLUMN {columna} {tipo_sql}'))

    _sincronizar_columnas_registros()


def sellar_imagen_evidencia(ruta_destino, stream_imagen, texto_sello):
    """Quema marca de agua antifraude en la esquina inferior derecha antes de guardar."""
    imagen = Image.open(stream_imagen)
    if imagen.mode not in ('RGB', 'RGBA'):
        imagen = imagen.convert('RGBA')

    overlay = Image.new('RGBA', imagen.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    texto = f"EVIDENCIA: {texto_sello}"
    bbox = draw.textbbox((0, 0), texto, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    padding_x, padding_y = 8, 4
    margin = 8

    x1 = max(margin, imagen.width - text_w - (padding_x * 2) - margin)
    y1 = max(margin, imagen.height - text_h - (padding_y * 2) - margin)
    x2 = imagen.width - margin
    y2 = imagen.height - margin

    draw.rectangle([x1, y1, x2, y2], fill=(0, 0, 0, 179))
    draw.text((x1 + padding_x, y1 + padding_y), texto, fill=(255, 255, 255, 255), font=font)

    base = imagen.convert('RGBA')
    sellada = Image.alpha_composite(base, overlay)

    ext = os.path.splitext(ruta_destino)[1].lower()
    if ext in ('.jpg', '.jpeg'):
        sellada.convert('RGB').save(ruta_destino, format='JPEG', quality=92)
    elif ext == '.png':
        sellada.save(ruta_destino, format='PNG')
    elif ext == '.webp':
        sellada.save(ruta_destino, format='WEBP', quality=92)
    else:
        sellada.convert('RGB').save(ruta_destino)


def _registro_modelo_a_dict(r):
    """Convierte un DBRegistro ORM al dict que esperan las vistas y rutas."""
    d = {
        'id': r.id,
        'transaccion_id': r.transaccion_id,
        'fecha': r.fecha,
        'banco': r.banco,
        'celular': r.celular,
        'cedula': r.cedula,
        'monto': r.monto,
        'usuario': r.usuario,
        'hora_limite': r.hora_limite,
        'expira_timestamp': r.expira_timestamp,
        'timestamp_creacion': r.timestamp_creacion,
        'detalles': r.detalles or {},
        'imagen': r.imagen,
        'asignado_a': r.asignado_a,
        'asignacion_estado': r.asignacion_estado,
        'estado': r.estado,
        'historial': r.historial or [],
        'liquidado': r.liquidado or False,
        'banco_real_retiro': r.banco_real_retiro,
        'minutos_demora': r.minutos_demora if r.minutos_demora is not None else 0.0,
        'motivo_fallo': r.motivo_fallo,
        'imagen_fallo': r.imagen_fallo,
    }
    if r.referencia_externa:
        d['referencia_externa'] = r.referencia_externa
    if r.origen_socio:
        d['origen_socio'] = r.origen_socio
    if r.es_prueba:
        d['es_prueba'] = r.es_prueba
    if r.codigo_prueba:
        d['codigo_prueba'] = r.codigo_prueba
    if r.alerta_deuda_firme:
        d['alerta_deuda_firme'] = r.alerta_deuda_firme
    if r.entorno_staging:
        d['entorno_staging'] = r.entorno_staging
    if r.notificado_deuda_1dia:
        d['notificado_deuda_1dia'] = r.notificado_deuda_1dia
    if r.notificado_vencimiento_10m:
        d['notificado_vencimiento_10m'] = r.notificado_vencimiento_10m
    if r.rescate_45m_activado:
        d['rescate_45m_activado'] = r.rescate_45m_activado
    if r.clientes_ficha is not None:
        d['clientes_ficha'] = r.clientes_ficha
    # NULL distingue pagos antiguos sin saldo registrado de un saldo ya agotado.
    if r.saldo_disponible is not None:
        d['saldo_disponible'] = r.saldo_disponible
    return d


def _usuario_dict_a_orm(username, info):
    return DBUsuario(
        username=username,
        password=info.get('password'),
        rol=info.get('rol'),
        nombre=info.get('nombre'),
        apellido=info.get('apellido'),
        email=info.get('email'),
        estado=info.get('estado'),
        disponible=info.get('disponible', True),
        auto_asignable=bool(info.get('auto_asignable', False)),
        telegram_id=info.get('telegram_id') or None,
        permisos=info.get('permisos', []),
    )


def _enlace_dict_a_orm(token, info):
    return DBEnlace(
        token=token,
        usuario=info.get('usuario'),
        fecha=info.get('fecha'),
        grupo=info.get('grupo', 'General'),
    )


def _registro_dict_a_orm(r):
    return DBRegistro(
        id=r['id'],
        transaccion_id=r.get('transaccion_id'),
        fecha=r.get('fecha'),
        banco=r.get('banco'),
        celular=r.get('celular'),
        cedula=r.get('cedula'),
        monto=r.get('monto'),
        saldo_disponible=r.get('saldo_disponible'),
        usuario=r.get('usuario'),
        hora_limite=r.get('hora_limite'),
        expira_timestamp=r.get('expira_timestamp'),
        timestamp_creacion=r.get('timestamp_creacion'),
        detalles=r.get('detalles'),
        imagen=r.get('imagen'),
        asignado_a=r.get('asignado_a'),
        asignacion_estado=r.get('asignacion_estado'),
        estado=r.get('estado'),
        historial=r.get('historial'),
        liquidado=r.get('liquidado', False),
        banco_real_retiro=r.get('banco_real_retiro'),
        minutos_demora=r.get('minutos_demora', 0.0),
        motivo_fallo=r.get('motivo_fallo'),
        imagen_fallo=r.get('imagen_fallo'),
        referencia_externa=r.get('referencia_externa'),
        origen_socio=r.get('origen_socio'),
        es_prueba=bool(r.get('es_prueba', False)),
        codigo_prueba=bool(r.get('codigo_prueba', False)),
        alerta_deuda_firme=bool(r.get('alerta_deuda_firme', False)),
        entorno_staging=bool(r.get('entorno_staging', False)),
        notificado_deuda_1dia=bool(r.get('notificado_deuda_1dia', False)),
        notificado_vencimiento_10m=bool(r.get('notificado_vencimiento_10m', False)),
        rescate_45m_activado=bool(r.get('rescate_45m_activado', False)),
        clientes_ficha=r.get('clientes_ficha'),
    )


def _calcular_minutos_demora_registro(registro):
    """Calcula minutos_demora sin asumir que timestamp_creacion sea numérico."""
    ts_creacion = registro.get('timestamp_creacion')
    if ts_creacion is not None:
        try:
            return round((time.time() - float(ts_creacion)) / 60, 1)
        except (TypeError, ValueError):
            pass
    try:
        creacion_dt = datetime.strptime(registro.get('fecha', ''), "%d/%m/%Y %H:%M")
        return round((hora_ecuador() - creacion_dt).total_seconds() / 60, 1)
    except (TypeError, ValueError):
        return 0.0


def guardar_datos():
    if es_entorno_staging():
        guardar_registros_pruebas()
        guardar_usuarios_pruebas()
        guardar_cobradores_pruebas()
        return

    if not SessionLocal:
        data_a_guardar = {
            'registros': registros,
            'sistema_config': sistema_config,
            'enlaces_db': enlaces_db,
            'grupos_creados': grupos_creados,
            'usuarios_db': usuarios_db,
            'historial_pagos': historial_pagos,
            'suscripciones_push': suscripciones_push,
        }
        temporal = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(os.path.abspath(DATA_FILE)), delete=False) as f:
                temporal = f.name
                json.dump(data_a_guardar, f, ensure_ascii=False, indent=4)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporal, DATA_FILE)
            return True
        except Exception as e:
            print("Error crítico al guardar en disco:", e)
            return False
        finally:
            if temporal and os.path.exists(temporal):
                os.remove(temporal)

    session = SessionLocal()
    try:
        usernames_memoria = set(usuarios_db.keys())
        for username, info in usuarios_db.items():
            session.merge(_usuario_dict_a_orm(username, info))
        query_usuarios = session.query(DBUsuario)
        if usernames_memoria:
            query_usuarios.filter(~DBUsuario.username.in_(usernames_memoria)).delete(synchronize_session=False)
        else:
            query_usuarios.delete(synchronize_session=False)

        tokens_memoria = set(enlaces_db.keys())
        for token, info in enlaces_db.items():
            session.merge(_enlace_dict_a_orm(token, info))
        query_enlaces = session.query(DBEnlace)
        if tokens_memoria:
            query_enlaces.filter(~DBEnlace.token.in_(tokens_memoria)).delete(synchronize_session=False)
        else:
            query_enlaces.delete(synchronize_session=False)

        ids_memoria = {r['id'] for r in registros if r.get('id') is not None}
        for r in registros:
            session.merge(_registro_dict_a_orm(r))
        query_registros = session.query(DBRegistro)
        if ids_memoria:
            query_registros.filter(~DBRegistro.id.in_(ids_memoria)).delete(synchronize_session=False)
        else:
            query_registros.delete(synchronize_session=False)

        misc_items = {
            'sistema_config': sistema_config,
            'grupos_creados': grupos_creados,
            'historial_pagos': historial_pagos,
            'suscripciones_push': suscripciones_push,
        }
        for clave, valor in misc_items.items():
            session.merge(DBMiscelaneo(clave=clave, valor=valor))
        session.query(DBMiscelaneo).filter(
            ~DBMiscelaneo.clave.in_(misc_items.keys())
        ).delete(synchronize_session=False)

        session.commit()
        return True
    except Exception as e:
        session.rollback()
        print("Error crítico al guardar en PostgreSQL:", e)
        return False
    finally:
        session.close()

def cargar_datos():
    global registros, sistema_config, enlaces_db, grupos_creados, usuarios_db, historial_pagos, suscripciones_push
    if not SessionLocal:
        print("⚠️ No hay base de datos configurada. Cargando modo local JSON...")
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    registros = data.get('registros', [])
                    sistema_config = data.get('sistema_config', {'auto_asignar': False})
                    enlaces_db = data.get('enlaces_db', {})
                    grupos_creados = data.get('grupos_creados', [])
                    usuarios_cargados = data.get('usuarios_db', {})
                    if usuarios_cargados:
                        usuarios_db = usuarios_cargados
                    historial_pagos = data.get('historial_pagos', [])
                    suscripciones_push = data.get('suscripciones_push', {})
                print("✅ Base de datos cargada exitosamente desde el Disco.")
            except Exception as e:
                print("Error crítico al cargar desde el disco:", e)
        return

    session = SessionLocal()
    try:
        usuarios_db = {
            u.username: {
                'password': u.password,
                'rol': u.rol,
                'permisos': u.permisos or [],
                'nombre': u.nombre,
                'apellido': u.apellido,
                'email': u.email,
                'estado': u.estado,
                'disponible': u.disponible if u.disponible is not None else True,
                'auto_asignable': bool(u.auto_asignable) if u.auto_asignable is not None else False,
                'telegram_id': u.telegram_id or '',
            }
            for u in session.query(DBUsuario).all()
        }

        enlaces_db = {
            e.token: {
                'usuario': e.usuario,
                'fecha': e.fecha,
                'grupo': e.grupo or 'General',
            }
            for e in session.query(DBEnlace).all()
        }

        registros = [
            _registro_modelo_a_dict(r)
            for r in session.query(DBRegistro).order_by(DBRegistro.id.desc()).all()
        ]

        misc = {m.clave: m.valor for m in session.query(DBMiscelaneo).all()}
        sistema_config = misc.get('sistema_config', {'auto_asignar': False})
        grupos_creados = misc.get('grupos_creados', [])
        historial_pagos = misc.get('historial_pagos', [])
        suscripciones_push = misc.get('suscripciones_push', {})
        print("✅ Base de datos POSTGRESQL cargada exitosamente en la App.")
    except Exception as e:
        print("Error crítico al cargar desde PostgreSQL:", e)
    finally:
        session.close()

def cargar_registros_pruebas():
    global registros_pruebas
    if os.path.exists(STAGING_DATA_FILE):
        try:
            with open(STAGING_DATA_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                registros_pruebas = data.get('registros', [])
            print("✅ Registros de staging cargados desde", STAGING_DATA_FILE)
        except Exception as e:
            print("Error al cargar registros de staging:", e)

def guardar_registros_pruebas():
    try:
        with open(STAGING_DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump({'registros': registros_pruebas}, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print("Error al guardar registros de staging:", e)

def cargar_usuarios_pruebas():
    global usuarios_pruebas
    if os.path.exists(STAGING_USERS_FILE):
        try:
            with open(STAGING_USERS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                usuarios_pruebas = data.get('usuarios_db', data.get('usuarios', {}))
        except Exception as e:
            print("Error al cargar usuarios de staging:", e)

def guardar_usuarios_pruebas():
    try:
        with open(STAGING_USERS_FILE, 'w', encoding='utf-8') as f:
            json.dump({'usuarios_db': usuarios_pruebas}, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print("Error al guardar usuarios de staging:", e)

def cargar_cobradores_pruebas():
    global cobradores_pruebas
    if os.path.exists(STAGING_COBRADORES_FILE):
        try:
            with open(STAGING_COBRADORES_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                cobradores_pruebas = data.get('cobradores_db', data.get('cobradores', {}))
        except Exception as e:
            print("Error al cargar cobradores de staging:", e)

def guardar_cobradores_pruebas():
    try:
        with open(STAGING_COBRADORES_FILE, 'w', encoding='utf-8') as f:
            json.dump({'cobradores_db': cobradores_pruebas}, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print("Error al guardar cobradores de staging:", e)

def simulador_usuarios_vacio():
    return not usuarios_pruebas and not cobradores_pruebas

def _es_cobrador_simulador(info):
    return info.get('rol') == 'cobrador' or 'procesar_retiros' in info.get('permisos', [])

def sembrar_simulador_desde_produccion():
    if not usuarios_db:
        return False
    return sincronizar_usuarios_desde_produccion() > 0

def sincronizar_usuarios_desde_produccion():
    """Copia exacta de usuarios_db hacia los JSON de staging."""
    global usuarios_pruebas, cobradores_pruebas
    usuarios_pruebas = {}
    cobradores_pruebas = {}
    for username, info in usuarios_db.items():
        clave = str(username).lower()
        copia = copy.deepcopy(info)
        if _es_cobrador_simulador(copia):
            cobradores_pruebas[clave] = copia
        else:
            usuarios_pruebas[clave] = copia
    guardar_usuarios_pruebas()
    guardar_cobradores_pruebas()
    total = len(usuarios_pruebas) + len(cobradores_pruebas)
    print(f"✅ Simulador: {total} usuario(s) sincronizado(s) desde producción.")
    return total

def usuario_existe_en_staging(username):
    clave = str(username).lower()
    return clave in usuarios_pruebas or clave in cobradores_pruebas

def obtener_usuario_staging(username):
    clave = str(username).lower()
    if clave in usuarios_pruebas:
        return usuarios_pruebas[clave]
    return cobradores_pruebas.get(clave)

def guardar_usuario_en_staging(username, info):
    global usuarios_pruebas, cobradores_pruebas
    clave = str(username).lower()
    usuarios_pruebas.pop(clave, None)
    cobradores_pruebas.pop(clave, None)
    if _es_cobrador_simulador(info):
        cobradores_pruebas[clave] = info
    else:
        usuarios_pruebas[clave] = info
    guardar_usuarios_pruebas()
    guardar_cobradores_pruebas()

def eliminar_usuario_de_staging(username):
    global usuarios_pruebas, cobradores_pruebas
    clave = str(username).lower()
    eliminado = usuarios_pruebas.pop(clave, None) or cobradores_pruebas.pop(clave, None)
    if eliminado is not None:
        guardar_usuarios_pruebas()
        guardar_cobradores_pruebas()
        return True
    return False

def crear_usuario_simulador_por_defecto():
    global usuarios_pruebas, cobradores_pruebas
    usuarios_pruebas = {
        'fernando': {
            'password': '12345',
            'rol': 'recaudador',
            'permisos': ['ver_retiros', 'procesar_retiros'],
            'nombre': 'Fernando',
            'estado': 'Activo',
            'disponible': True,
        }
    }
    cobradores_pruebas = {}
    guardar_usuarios_pruebas()
    guardar_cobradores_pruebas()
    print("✅ Simulador: usuario por defecto creado (fernando / 12345).")

def asegurar_datos_simulador():
    """Si los JSON de prueba no existen o están vacíos, copia producción o crea Fernando."""
    if not simulador_usuarios_vacio():
        return
    if not sembrar_simulador_desde_produccion():
        crear_usuario_simulador_por_defecto()

def inicializar_simulador_por_defecto():
    asegurar_datos_simulador()

def db_registros():
    return registros_pruebas if es_entorno_staging() else registros

def db_usuarios():
    if es_entorno_staging():
        return {**usuarios_pruebas, **cobradores_pruebas}
    return usuarios_db

def login_url_simulador():
    return '/pruebas/login'

def asegurar_sesion_produccion():
    if 'usuario' not in session or session.get('entorno') != 'produccion':
        return redirect(url_for('login'))
    return None

def asegurar_sesion_simulador():
    if 'usuario' not in session or session.get('entorno') != 'pruebas':
        return redirect('/pruebas/login')
    return None

cargar_datos()
cargar_registros_pruebas()
cargar_usuarios_pruebas()
cargar_cobradores_pruebas()
inicializar_simulador_por_defecto()
# ==========================================

def extraer_datos_imagen_ocr(image_bytes_list):
    if not openai_client: return None
    try:
        content_list = []
        prompt_experto = """
        Actúa como un Especialista en Extracción de Datos de Códigos de Retiro (Ecuador).
        Analiza TODAS las imágenes enviadas juntas y cruza la información para armar el JSON.
        
        REGLAS DE BANCOS:
        1. BANCO GUAYAQUIL: Si dice "Efectivo móvil" o tiene DOS códigos. 
           - "CLAVE_ENVIO" = el primer código. "CLAVE_RETIRO" = el segundo código.
        2. BANCO PICHINCHA: Si dice "Pichincha" y da un solo código de retiro.
           - "CLAVE_RETIRO" = el código.
        3. BANCO PRODUBANCO: Si menciona "Produbanco" u "Orden de retiro sin tarjeta".
           - Busca el código de 6 dígitos que a veces llega por SMS.
           - "CLAVE_RETIRO" = ese código de 6 dígitos.

        FORMATO JSON ESTRICTO:
        {
         "BANCO": "pichincha, guayaquil, produbanco u otro",
         "MONTO": "Extrae ÚNICAMENTE el valor real del retiro, pago o transferencia (suele ser el número principal, el más grande o tener un signo negativo '-'). DEBES IGNORAR TOTALMENTE cualquier número asociado a textos como 'Saldo', 'Saldo disponible', 'Saldo después del movimiento' o 'Disponible'. Solo devuelve el número final en formato decimal (ej. 70.00).",
         "CELULAR": "Número de celular asociado o ''",
         "CEDULA": "Número de cédula, C.I., o documento de identidad si aparece, sino ''",
         "CLAVE_RETIRO": "El código PIN principal",
         "CLAVE_ENVIO": "Código de envío (solo Guayaquil)"
        }
        NO inventes datos si no están en ninguna foto.
        """
        content_list.append({"type": "text", "text": prompt_experto})
        for img_bytes in image_bytes_list:
            base64_image = base64.b64encode(img_bytes).decode("utf-8")
            content_list.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}})
            
        response = openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": content_list}],
            max_tokens=300,
            response_format={"type": "json_object"}
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        print(f"Error procesando OCR: {e}")
        return None

@app.route('/api/procesar_ocr', methods=['POST'])
def procesar_ocr():
    archivos = request.files.getlist('imagenes')
    if not archivos or archivos[0].filename == '':
        return jsonify({"error": "No se enviaron imágenes"}), 400
    image_bytes_list = [f.read() for f in archivos]
    datos_ia = extraer_datos_imagen_ocr(image_bytes_list)
    if datos_ia:
        return jsonify(datos_ia)
    else:
        return jsonify({"error": "Error procesando IA"}), 500

def descargar_imagen_desde_url(url):
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            response = client.get(url)
            response.raise_for_status()
            nombre_base = secure_filename(url.split('/')[-1].split('?')[0]) or 'comprobante.jpg'
            if '.' not in nombre_base:
                nombre_base = f"{nombre_base}.jpg"
            nombre = secure_filename(f"fercho_{hora_ecuador().strftime('%Y%m%d%H%M%S')}_{nombre_base}")
            with open(os.path.join(app.config['UPLOAD_FOLDER'], nombre), 'wb') as f:
                f.write(response.content)
            return nombre
    except Exception as ex:
        print(f"❌ Error descargando imagen Fercho desde {url}:", repr(ex))
        return None

@app.route('/api/v1/recibir_ticket_socio', methods=['POST'])
def recibir_ticket_socio():
    if not recepcion_codigos_abierta():
        return jsonify({'error': 'Sistema fuera de horario'}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _rechazar_ticket_socio('JSON inválido')

    cfo_ticket_id = data.get('cfo_ticket_id')
    if not cfo_ticket_id:
        return _rechazar_ticket_socio('cfo_ticket_id es requerido')

    for r in db_registros():
        if r.get('referencia_externa') == cfo_ticket_id and r.get('origen_socio') == 'fercho':
            return jsonify({'error': 'Ticket duplicado'}), 409

    banco = str(data.get('banco') or '').strip().lower()
    banco = {'banco pichincha': 'pichincha', 'banco guayaquil': 'guayaquil',
             'banco de guayaquil': 'guayaquil', 'banco produbanco': 'produbanco'}.get(banco, banco)
    monto_total_str = str(data.get('monto', '')).strip()
    usuario = str(data.get('usuario', 'Desconocido')).strip()
    celular = str(data.get('celular', '')).strip()
    cedula = str(data.get('cedula', '')).strip()

    def codigo(campo):
        valor = data.get(campo)
        return str(valor).strip() if type(valor) in (str, int) else ''

    codigo_recibido = codigo('codigo_pichincha')
    clave_retiro = codigo('guayaquil_retiro')
    clave_envio = codigo('guayaquil_envio')
    codigo_seguridad = codigo('seguridad')
    # El socio envía códigos ya extraídos. Comprobarlos antes de descargar su imagen.
    activos = sistema_config.get('bancos_activos', {})
    error = error_datos_retiro(banco, monto_total_str, codigo_recibido, clave_retiro, clave_envio, activos)
    if error:
        return _rechazar_ticket_socio(error, 403 if not activos.get(banco, True) else 400)

    url_imagen = (
        data.get('url_imagen')
        or data.get('imagen_url')
        or data.get('image_url')
        or data.get('url')
    )
    str_imagenes = None
    if url_imagen:
        nombre_guardado = descargar_imagen_desde_url(str(url_imagen).strip())
        if nombre_guardado:
            str_imagenes = nombre_guardado

    transaccion_id, error = insertar_registro_retiro(
        banco, celular, cedula, monto_total_str,
        codigo_recibido, clave_retiro, clave_envio, codigo_seguridad,
        str_imagenes, [f"FERCHO - {usuario}"],
        origen_historial='Recibido vía API Fercho',
        referencia_externa=cfo_ticket_id,
        origen_socio='fercho',
    )

    if error == 'duplicado':
        return jsonify({'error': 'Código de retiro duplicado'}), 409
    if error or not transaccion_id:
        return _rechazar_ticket_socio(error or 'No se pudo guardar el retiro.', 503)

    return jsonify({'status': 'ok'})

def hora_ecuador():
    return datetime.utcnow() - timedelta(hours=5)


def dentro_horario_atencion(ahora=None):
    """Horario de recepción en Ecuador, independiente del huso horario del servidor."""
    ahora = ahora if ahora is not None else hora_ecuador()
    if ahora.weekday() == 6:
        return False
    hora_cierre = 18 if ahora.weekday() == 5 else 20
    return 9 <= ahora.hour < hora_cierre


def recepcion_codigos_abierta(ahora=None):
    """El calendario manda; un cierre manual solo afecta al día en que se hizo."""
    ahora = ahora if ahora is not None else hora_ecuador()
    if not dentro_horario_atencion(ahora):
        return False
    cierre_manual_hoy = (
        sistema_config.get('horario_cierre_manual_fecha') == ahora.strftime('%Y-%m-%d')
        and not sistema_config.get('horario_activo', True)
    )
    return not cierre_manual_hoy

# --- DEFENSA ACTIVA Y RESPALDOS ---
bloqueos_ip = {}  # { '192.168.1.1': {'fallos': 3, 'bloqueado_hasta': None} }

def realizar_respaldo_diario():
    carpeta_respaldos = '/var/data/respaldos' if os.path.exists('/var/data') else 'respaldos'
    os.makedirs(carpeta_respaldos, exist_ok=True)
    hoy = hora_ecuador().strftime('%Y-%m-%d')
    archivo_destino = os.path.join(carpeta_respaldos, f"backup_DB_{hoy}.json")

    if not os.path.exists(archivo_destino) and os.path.exists(DATA_FILE):
        try:
            shutil.copy2(DATA_FILE, archivo_destino)
            guardar_log_seguridad('INFO', 'Sistema', f'💾 Respaldo automático de base de datos creado: backup_DB_{hoy}.json')
        except Exception as e:
            guardar_log_seguridad('MEDIO', 'Error de Respaldo', f'No se pudo crear el respaldo: {str(e)}')

def limpiar_ip(request_obj):
    if not request_obj:
        return 'Interno'
    ip_raw = request_obj.headers.get('X-Forwarded-For', request_obj.remote_addr)
    return ip_raw.split(',')[0].strip()

def traducir_accion(path, form_data):
    """Traduce un payload crudo de POST a lenguaje humano."""
    if not form_data:
        return "Sin detalles"

    try:
        if '/asignar' in path:
            return f"Asignó el código de retiro al cobrador: {form_data.get('trabajador', 'Desconocido').capitalize()}"
        elif '/marcar_retirado' in path:
            return "Marcó un código como RETIRADO exitosamente."
        elif '/marcar_fallido' in path:
            return f"Marcó un código como FALLIDO. Motivo: {form_data.get('motivo', 'No especificado')}"
        elif '/marcar_recibido' in path:
            return f"Recibió liquidación de {form_data.get('cobrador', 'alguien')} por ${form_data.get('monto_recibido', '0')} vía {form_data.get('metodo_pago', 'Efectivo')}"
        elif '/login' in path:
            return f"Intento de acceso con el usuario: {form_data.get('username', '')}"
        elif '/crear_link' in path:
            return f"Creó un nuevo enlace de cobro para: {form_data.get('usuario_cliente', '')}"
        elif '/retiro' in path or '/widget_retiro' in path:
            # Traducción limpia para cuando un cliente envía un código
            monto = form_data.get('monto', '0.00')
            banco = form_data.get('banco', 'desconocido').capitalize()
            # Intentar obtener el nombre del cliente de diferentes posibles campos del form
            cliente = form_data.get('usuario') or form_data.get('usuarios_magis') or form_data.get('cliente_externo') or 'Desconocido'
            return f"El cliente envió un nuevo código de retiro de ${monto} ({banco}) para la cuenta: {cliente}"
        else:
            detalles = ", ".join([f"{k}: {v}" for k, v in form_data.items() if 'password' not in k.lower() and 'imagen' not in k.lower()])
            return f"Datos de formulario enviados: {detalles}"
    except Exception:
        return "Acción registrada."

def obtener_archivo_log(fecha_str=None):
    carpeta_logs = '/var/data/auditoria' if os.path.exists('/var/data') else 'auditoria'
    os.makedirs(carpeta_logs, exist_ok=True)
    if not fecha_str:
        fecha_str = hora_ecuador().strftime('%Y-%m-%d')
    return os.path.join(carpeta_logs, f"seguridad_{fecha_str}.json")

def guardar_log_seguridad(nivel, tipo, mensaje, request_obj=None, traceback_info=""):
    archivo = obtener_archivo_log()
    ip_real = limpiar_ip(request_obj)
    url_limpia = request_obj.path if request_obj else 'Sistema'

    nuevo_log = {
        'id': int(time.time() * 1000) + random.randint(1, 999),
        'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M:%S"),
        'nivel': nivel,
        'tipo': tipo,
        'mensaje': str(mensaje),
        'url': url_limpia,
        'ip': ip_real,
        'detalles': str(traceback_info)
    }

    logs_hoy = []
    if os.path.exists(archivo):
        try:
            with open(archivo, 'r', encoding='utf-8') as f:
                logs_hoy = json.load(f)
        except Exception:
            pass

    logs_hoy.insert(0, nuevo_log)
    if len(logs_hoy) > 3000:
        logs_hoy.pop()

    try:
        with open(archivo, 'w', encoding='utf-8') as f:
            json.dump(logs_hoy, f, ensure_ascii=False, indent=4)
    except Exception:
        pass

def cargar_logs_hoy():
    archivo = obtener_archivo_log()
    if os.path.exists(archivo):
        try:
            with open(archivo, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return []
    return []

# Palabras clave para el filtro "Solo Operaciones Finales" del SOC
PALABRAS_OPERACION_FINAL_SOC = (
    'retirado',
    'dinero en mano',
    'no salió',
    'no salio',
    'fallido',
    'expirado',
    'vencido',
)

def es_operacion_final_soc(log):
    """True si el log corresponde a un cierre de código (retiro, fallo, expiración)."""
    if not isinstance(log, dict):
        return False
    tipo = str(log.get('tipo', '')).strip()
    if tipo == 'Visita de Página':
        return False
    texto = f"{log.get('mensaje', '')} {log.get('detalles', '')}".lower()
    coincide = any(palabra in texto for palabra in PALABRAS_OPERACION_FINAL_SOC)
    if tipo == 'Clic en Interfaz':
        return coincide
    return coincide

def filtrar_logs_operaciones_finales(logs):
    return [log for log in logs if es_operacion_final_soc(log)]

# Patrones de ataque comunes
PAYLOADS_PELIGROSOS = re.compile(r'(?i)(<script|%3Cscript|UNION.+SELECT|SELECT.+FROM|DROP\s+TABLE|wp-admin|\.env|\.git|\.\./\.\.)')

@app.before_request
def escudo_seguridad():
    # Ignorar rutas estáticas
    if request.path.startswith('/static/'):
        return

    ip_cliente = limpiar_ip(request)
    if ip_cliente in bloqueos_ip:
        info = bloqueos_ip[ip_cliente]
        if info['bloqueado_hasta'] and time.time() < info['bloqueado_hasta']:
            return "IP Bloqueada temporalmente por intentos fallidos de seguridad.", 403
        elif info['bloqueado_hasta'] and time.time() >= info['bloqueado_hasta']:
            del bloqueos_ip[ip_cliente]

    # 1. Escanear URL
    if PAYLOADS_PELIGROSOS.search(request.path) or PAYLOADS_PELIGROSOS.search(request.query_string.decode('utf-8', 'ignore')):
        guardar_log_seguridad('GRAVE', 'Intento de Hackeo (URL)', 'Se detectó un payload malicioso en la URL.', request)
        return "Acceso denegado por políticas de seguridad.", 403

    # 2. Escanear Formularios (POST)
    if request.method == 'POST' and request.form:
        for key, value in request.form.items():
            if PAYLOADS_PELIGROSOS.search(str(value)):
                guardar_log_seguridad('GRAVE', 'Intento de Hackeo (Formulario)', f'Payload malicioso en el campo: {key}', request)
                return "Acceso denegado. Contenido no permitido.", 403

@app.route('/api/obtener_logs_seguridad')
def api_obtener_logs():
    if session.get('rol') != 'supremo':
        return jsonify([])

    fecha_req = request.args.get('fecha')
    solo_operaciones = request.args.get('solo_operaciones', '').lower() in ('1', 'true', 'yes', 'on')
    carpeta_logs = '/var/data/auditoria' if os.path.exists('/var/data') else 'auditoria'

    if fecha_req:
        archivo = obtener_archivo_log(fecha_req)
        if os.path.exists(archivo):
            try:
                with open(archivo, 'r', encoding='utf-8') as f:
                    logs = json.load(f)
                    if solo_operaciones:
                        logs = filtrar_logs_operaciones_finales(logs)
                    return jsonify(logs)
            except Exception:
                return jsonify([])
        return jsonify([])

    todos_los_logs = []
    if os.path.exists(carpeta_logs):
        archivos = sorted([f for f in os.listdir(carpeta_logs) if f.startswith('seguridad_') and f.endswith('.json')], reverse=True)

        for arch in archivos[:7]:
            try:
                with open(os.path.join(carpeta_logs, arch), 'r', encoding='utf-8') as f:
                    todos_los_logs.extend(json.load(f))
            except Exception:
                pass

    if solo_operaciones:
        todos_los_logs = filtrar_logs_operaciones_finales(todos_los_logs)

    return jsonify(todos_los_logs)

@app.route('/api/rastreador_clics', methods=['POST'])
def rastreador_clics():
    # Recibe los clics silenciosos del frontend
    if not request.is_json:
        return jsonify({'status': 'ok'})
    data = request.get_json()
    usuario = session.get('usuario', 'Visitante').capitalize()
    elemento = str(data.get('elemento', 'Desconocido')).strip()
    url_actual = str(data.get('url', 'Desconocida')).split('?')[0].split('#')[0]

    if elemento:
        guardar_log_seguridad('INFO', 'Clic en Interfaz', f'👤 {usuario} hizo clic en "{elemento}"', request, f"Ruta actual: {url_actual}")
    return jsonify({'status': 'ok'})

@app.after_request
def auditar_movimientos_sistema(response):
    # La edición de fichas tiene auditoría transaccional propia, sin registrar el formulario/CSRF.
    if request.blueprint == 'caidos' or request.endpoint in ('ficha_cliente', 'comprobante_ficha'):
        return response
    rutas_ignoradas = ['/static/', '/centro_seguridad', '/obtener_ubicaciones', '/sw.js', '/api/', '/ver_imagen/', '/favicon.ico']
    if any(request.path.startswith(ruta) for ruta in rutas_ignoradas):
        return response

    usuario = session.get('usuario', 'Visitante').capitalize()

    # 1. Auditar Visitas (GET)
    if request.method == 'GET':
        guardar_log_seguridad('BAJO', 'Visita de Página', f'👀 {usuario} entró a la sección', request, f"Ruta: {request.path}")

    # 2. Auditar Acciones (POST) — login se audita en vista_login
    elif request.method == 'POST' and '/login' not in request.path and not g.get('retiro_rechazado'):
        datos_seguros = {k: v for k, v in request.form.items() if 'password' not in k.lower() and 'imagen' not in k.lower()}
        rol_usuario = session.get('rol', 'Desconocido').upper()
        accion_traducida = traducir_accion(request.path, datos_seguros)

        guardar_log_seguridad('INFO', 'Acción Operativa', f'[{rol_usuario}] {usuario} -> {accion_traducida}', request, f"Ruta: {request.path}")

        # NUEVO: DETECTOR GLOBAL DE ANOMALÍAS DE TIEMPO
        try:
            import time
            id_involucrado = request.form.get('id') or request.form.get('id_deuda') or request.form.get('id_revision')
            if id_involucrado:
                id_num = int(str(id_involucrado).replace('total_', ''))
                for r in db_registros():
                    if r.get('id') == id_num:
                        if 'timestamp_creacion' in r:
                            dias_antiguedad = (time.time() - r['timestamp_creacion']) / 86400
                            if dias_antiguedad >= 2: # Detecta manipulación después de 48 horas
                                guardar_log_seguridad('GRAVE', 'Anomalía Temporal', f'🚨 ATENCIÓN: {usuario} alteró un registro anormalmente antiguo ({round(dias_antiguedad)} días de desfase). Cliente: {r.get("usuario", "Desconocido")}', request)
                        break
        except Exception:
            pass

    # 3. INYECTAR EL ESPÍA INVISIBLE EN EL HTML
    if response.content_type and 'text/html' in response.content_type:
        spy_script = b"""
        <script>
        document.addEventListener('click', function(e) {
            let target = e.target.closest('button, a, input[type="submit"]');
            if(target) {
                let texto = target.innerText || target.value || target.id || 'Elemento Web';
                fetch('/api/rastreador_clics', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({elemento: texto.substring(0, 60), url: window.location.pathname})
                }).catch(err => {});
            }
        });
        </script>
        </body>
        """
        response.data = response.data.replace(b'</body>', spy_script)

    return response

@app.errorhandler(500)
def error_interno(e):
    error_trace = traceback.format_exc()
    guardar_log_seguridad('MEDIO', 'Error del Sistema (500)', str(e), request, error_trace)
    return "Ocurrió un error interno. El administrador ha sido notificado.", 500

@app.errorhandler(404)
def pagina_no_encontrada(e):
    # No registrar si es un bot buscando basura típica de wordpress
    if 'wp-' not in request.path and '.php' not in request.path and 'favicon.ico' not in request.path:
        guardar_log_seguridad('BAJO', 'Página no encontrada (404)', f'Ruta solicitada: {request.path}', request)
    return "Página no encontrada", 404

def esta_expirado(hora_limite_str, fecha_creacion_str):
    if not hora_limite_str: return False
    try:
        ahora = hora_ecuador()
        creacion = datetime.strptime(fecha_creacion_str, "%d/%m/%Y %H:%M")
        h, m = map(int, hora_limite_str.split(':'))
        fecha_objetivo = creacion.replace(hour=h, minute=m, second=0, microsecond=0)
        if fecha_objetivo < creacion and (creacion.hour - fecha_objetivo.hour > 12):
            fecha_objetivo += timedelta(days=1)
        return ahora >= fecha_objetivo
    except Exception as e:
        return False

def vencimiento_codigo_asignado(registro):
    """Plazo de lectura para la tarjeta; nunca reinicia ni modifica el retiro."""
    if 'expira_timestamp' in registro:
        try:
            vencimiento = float(registro['expira_timestamp'])
            if math.isfinite(vencimiento) and vencimiento > 0:
                return vencimiento
        except (TypeError, ValueError, OverflowError):
            pass
    try:
        creacion = datetime.strptime(registro.get('fecha', ''), '%d/%m/%Y %H:%M')
        horas, minutos = map(int, registro.get('hora_limite', '').split(':'))
        vencimiento = creacion.replace(hour=horas, minute=minutos, second=0, microsecond=0)
        if vencimiento < creacion and creacion.hour - vencimiento.hour > 12:
            vencimiento += timedelta(days=1)
        return vencimiento.replace(tzinfo=timezone(timedelta(hours=-5))).timestamp()
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None

ESTADOS_DEUDA_CERRABLE_ERP = ['fallido', 'expirado', 'fallido_revision', 'pendiente_de_cruce']
ESTADOS_CAIDOS_TARJETA = ('fallido', 'fallido_revision', 'expirado')
ESTADO_PENDIENTE_CRUCE = 'pendiente_de_cruce'
ESTADOS_DEUDA_HISTORIAL = ('expirado', 'fallido', 'saldado', 'fallido_revision', 'fusionado', 'pendiente_de_cruce')
ESTADOS_DEUDA_ACTIVA_HISTORIAL = ('fallido', 'fallido_revision', 'expirado', ESTADO_PENDIENTE_CRUCE)

def total_deuda_activa_usuario(registros_usuario):
    total = 0.0
    for r in registros_usuario:
        if r.get('estado') in ESTADOS_DEUDA_ACTIVA_HISTORIAL:
            try:
                total += float(r.get('monto', 0) or 0)
            except (TypeError, ValueError):
                pass
    return total

def ordenar_deudas_agrupadas_por_prioridad(deudas_agrupadas):
    """Deudores activos primero (mayor monto arriba); luego usuarios sin deuda firme."""
    def clave_orden(item):
        usuario, registros = item
        total_activa = total_deuda_activa_usuario(registros)
        tiene_activa = any(r.get('estado') in ESTADOS_DEUDA_ACTIVA_HISTORIAL for r in registros)
        return (0 if tiene_activa else 1, -total_activa, str(usuario).lower())

    return dict(sorted(deudas_agrupadas.items(), key=clave_orden))

def es_deuda_cruzable(estado):
    return estado in ('fallido', 'expirado', 'fallido_revision', ESTADO_PENDIENTE_CRUCE)

def contar_pendientes_gestion(regs, url_prefix=''):
    """Contadores para alerta de gestión (Supremo / Reportes): caídos y expirados."""
    cantidad_caidos = 0
    cantidad_expirados = 0

    for r in regs:
        if not url_prefix and r.get('es_prueba', False):
            continue
        estado = r.get('estado')
        if estado in ('fallido', 'fallido_revision'):
            cantidad_caidos += 1
        elif estado == 'expirado':
            cantidad_expirados += 1

    return cantidad_caidos, cantidad_expirados

def ocultar_deudas_previas_tras_retiro_exitoso(regs, registro_retirado, hora_actual):
    """
    Si el mismo cliente y cobrador ya tenían un código caído, lo oculta de la tarjeta
    del panel pero lo conserva en BD como 'pendiente_de_cruce' para cruce manual.
    """
    clave_cliente = normalizar_clave_cliente(registro_retirado.get('usuario', ''))
    cobrador = registro_retirado.get('asignado_a')
    id_retirado = registro_retirado.get('id')
    if not clave_cliente or not cobrador or id_retirado is None:
        return 0

    ocultados = 0
    for r in regs:
        if r.get('id') == id_retirado:
            continue
        if r.get('asignado_a') != cobrador:
            continue
        if normalizar_clave_cliente(r.get('usuario', '')) != clave_cliente:
            continue
        if r.get('estado') not in ESTADOS_CAIDOS_TARJETA:
            continue
        if r.get('id') is not None and id_retirado is not None and r.get('id') >= id_retirado:
            continue

        estado_anterior = r.get('estado')
        r['estado'] = ESTADO_PENDIENTE_CRUCE
        r.setdefault('historial', []).append(
            f"[{hora_actual}] 👁️ Oculto de tarjeta — Retiro exitoso #{id_retirado} del mismo cliente. "
            f"Estado anterior: {estado_anterior}. Pendiente de cruce manual."
        )
        ocultados += 1

    return ocultados

def normalizar_referencia_venta(val):
    if val is None:
        return None
    ref = str(val).strip()
    return ref if ref else None

def extraer_referencias_payload_erp(data):
    referencias = []
    for key in ('referencia_externa', 'sale_id', 'meta_sale_id'):
        ref = normalizar_referencia_venta(data.get(key))
        if ref and ref not in referencias:
            referencias.append(ref)
    return referencias

def registro_coincide_referencia_erp(registro, referencias):
    ref_registro = normalizar_referencia_venta(registro.get('referencia_externa'))
    if not ref_registro:
        return False
    return ref_registro in referencias

def format_num_deuda(val):
    return int(val) if float(val).is_integer() else round(float(val), 2)

def aplicar_pago_erp_a_deuda(deuda_record, monto_aprobado, referencia_usada):
    """Cierra o abona una deuda marcada como No salió / expirada según el pago del ERP."""
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    monto_deuda = float(deuda_record.get('monto', 0) or 0)
    estado_anterior = deuda_record.get('estado')

    deuda_record['recuperacion_erp'] = True
    deuda_record['referencia_erp_pago'] = referencia_usada

    if monto_aprobado is None:
        deuda_record['estado'] = 'saldado'
        deuda_record['historial'].append(
            f"[{hora_actual}] ✅ Saldada por ERP — Pago alternativo aprobado (ref. {referencia_usada}). "
            f"Estado anterior: {estado_anterior}."
        )
        return 'saldado_total'

    if monto_aprobado >= monto_deuda:
        deuda_record['estado'] = 'saldado'
        deuda_record['historial'].append(
            f"[{hora_actual}] ✅ Deuda recuperada — Pago aprobado por ERP "
            f"(ref. {referencia_usada}, ${format_num_deuda(monto_aprobado)}). "
            f"Estado anterior: {estado_anterior}."
        )
        return 'saldado_total'

    restante = monto_deuda - monto_aprobado
    deuda_record['monto'] = str(format_num_deuda(restante))
    deuda_record['historial'].append(
        f"[{hora_actual}] ⚠️ Abono parcial registrado por ERP "
        f"(${format_num_deuda(monto_aprobado)}). Ref: {referencia_usada}. "
        f"Saldo pendiente: ${format_num_deuda(restante)}."
    )
    return 'abono_parcial'

def procesar_pago_aprobado_erp(data):
    referencias = extraer_referencias_payload_erp(data)
    if not referencias:
        return None, 'Se requiere referencia_externa, sale_id o meta_sale_id', 400

    es_prueba = bool(data.get('es_prueba'))
    regs = registros_pruebas if es_prueba else registros

    monto_raw = data.get('monto')
    if monto_raw is None:
        monto_raw = data.get('monto_aprobado', data.get('amount'))

    monto_aprobado = None
    if monto_raw is not None and str(monto_raw).strip() != '':
        try:
            monto_aprobado = float(monto_raw)
            if monto_aprobado < 0:
                return None, 'El monto aprobado no puede ser negativo', 400
        except (ValueError, TypeError):
            return None, 'monto inválido', 400

    referencia_principal = referencias[0]
    actualizados = []

    for r in regs:
        if r.get('estado') not in ESTADOS_DEUDA_CERRABLE_ERP:
            continue
        if not registro_coincide_referencia_erp(r, referencias):
            continue

        resultado = aplicar_pago_erp_a_deuda(r, monto_aprobado, referencia_principal)
        actualizados.append({
            'id': r['id'],
            'usuario': r.get('usuario'),
            'resultado': resultado,
            'estado_nuevo': r.get('estado'),
            'monto_restante': r.get('monto'),
        })

    if not actualizados:
        return None, 'No se encontró deuda activa (No salió / expirada) asociada a esa referencia', 404

    if es_prueba:
        guardar_registros_pruebas()
    else:
        guardar_datos()

    return actualizados, 'ok', 200

def extraer_nombre_cliente_erp(data):
    """Extrae el nombre del cliente del payload del ERP, incluyendo objetos anidados."""
    if not isinstance(data, dict):
        return ''

    claves_directas = ('client_name', 'cliente', 'customer_name', 'nombre_cliente', 'nombre', 'client', 'customer')
    for key in claves_directas:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            for subkey in ('name', 'client_name', 'nombre', 'full_name', 'customer_name', 'cliente'):
                subval = val.get(subkey)
                if subval is not None and str(subval).strip():
                    return str(subval).strip()

    for nested_key in ('client', 'customer', 'cliente', 'cliente_data', 'customer_data', 'buyer', 'comprador'):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            for subkey in ('name', 'client_name', 'nombre', 'full_name', 'customer_name', 'cliente'):
                subval = nested.get(subkey)
                if subval is not None and str(subval).strip():
                    return str(subval).strip()
        elif isinstance(nested, str) and nested.strip():
            return nested.strip()

    return ''

def extraer_clave_cruce_deuda_erp(data):
    """Obtiene nombre de cliente o referencia de venta desde el payload del ERP."""
    nombre = extraer_nombre_cliente_erp(data)
    if nombre:
        return nombre
    referencias = extraer_referencias_payload_erp(data)
    if referencias:
        return referencias[0]
    return ''

def procesar_cruce_deuda_socio(cliente, es_entorno_prueba=False):
    regs = registros_pruebas if es_entorno_prueba else registros
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    modificados = 0
    cliente_buscado = cliente.lower().strip()

    for r in regs:
        usuario_db = r.get('usuario', '').lower().replace('🔴 [prueba] ', '').strip()
        ref_db = str(r.get('referencia_externa', '')).strip().lower()
        es_deuda = r.get('estado') in ['fallido', 'fallido_revision', 'expirado']
        coincide_cliente = cliente_buscado and cliente_buscado in usuario_db
        coincide_referencia = cliente_buscado and ref_db and cliente_buscado == ref_db

        if es_deuda and (coincide_cliente or coincide_referencia):
            r['estado'] = 'saldado'
            r['historial'].append(f"[{hora_actual}] 💳 Deuda cruzada y cerrada automáticamente por pago en el ERP del socio.")
            modificados += 1

    if modificados > 0:
        if es_entorno_prueba:
            guardar_registros_pruebas()
        else:
            guardar_datos()

    return modificados

def ejecutar_webhook_erp_pago_aprobado():
    """Recibe el webhook del ERP, cruza deudas y responde success al socio."""
    api_key_servidor = os.environ.get('CODIGOS_RETIRO_WEBHOOK_API_KEY', '').strip()
    if not api_key_servidor:
        app.logger.error('La variable de entorno no se está leyendo en Flask')
        return jsonify({'error': 'Webhook no configurado en el servidor'}), 503

    api_key_cliente = (request.headers.get('X-API-Key') or '').strip()
    if api_key_cliente != api_key_servidor:
        return jsonify({'error': 'No autorizado'}), 401

    data = request.get_json(silent=True)
    app.logger.info(f"Payload ERP recibido: {data}")

    if not data:
        return jsonify({'error': 'JSON inválido'}), 400

    nombre_extraido = extraer_nombre_cliente_erp(data)
    if not nombre_extraido:
        nombre_extraido = extraer_clave_cruce_deuda_erp(data) or ''

    app.logger.info(f"Webhook ERP: clave de cruce extraída = «{nombre_extraido}»")

    es_prueba = bool(data.get('es_prueba'))
    modificados = procesar_cruce_deuda_socio(nombre_extraido, es_entorno_prueba=es_prueba)

    app.logger.info(
        f"Webhook ERP pago-aprobado: es_prueba={es_prueba}, modificados={modificados}"
    )

    return jsonify({'success': True, 'modificados': modificados}), 200

@app.route('/api/webhook/erp/pago-aprobado', methods=['POST'])
def webhook_erp_pago_aprobado():
    """Recibe alertas del ERP cuando un cliente paga una factura retrasada/rechazada."""
    return ejecutar_webhook_erp_pago_aprobado()

@app.route('/api/v1/saldar_deuda_externa', methods=['POST'])
def api_saldar_deuda():
    data = request.get_json()
    if not data or 'cliente' not in data:
        return jsonify({"error": "Faltan datos requeridos (cliente)"}), 400

    modificados = procesar_cruce_deuda_socio(data['cliente'], es_entorno_prueba=False)
    return jsonify({"success": True, "registros_saldados": modificados, "mensaje": "Deudas cruzadas exitosamente."})

@app.before_request
def mantenimiento_datos():
    if request.endpoint == 'revision_cobradores' or (
        request.endpoint == 'static' and request.view_args.get('filename') in
        ('revision_cobradores.css', 'revision_cobradores.js',
         'bancos/pichincha.svg', 'bancos/guayaquil.svg', 'bancos/produbanco.png')
    ):
        return
    # Consultar/editar contactos nunca ejecuta mantenimiento de retiros o deudas.
    if request.blueprint == 'caidos' or request.endpoint in ('ficha_cliente', 'comprobante_ficha'):
        return
    realizar_respaldo_diario()
    cambios_realizados = False
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    tiempo_ahora = time.time()
    regs = db_registros()

    # --- 🛠️ AUTO-REPARADOR DE IDs DUPLICADOS ---
    ids_vistos = set()
    # Leemos la lista al revés para que los códigos viejos conserven su ID original
    for r in reversed(regs):
        if r.get('id') in ids_vistos:
            # Si encontramos un clon, le damos un ID único basado en milisegundos
            r['id'] = int(tiempo_ahora * 1000) + random.randint(1, 9999)
            cambios_realizados = True
        ids_vistos.add(r.get('id'))
    
    for r in regs:
        if r['estado'] == 'activo':
            vencimiento = vencimiento_codigo_asignado({'expira_timestamp': r.get('expira_timestamp')})
            if vencimiento is not None:
                tiempo_restante = vencimiento - tiempo_ahora

                # === ESCUADRÓN DE RESCATE (45 minutos) ===
                if (
                    not r.get('asignado_a')
                    and 0 < tiempo_restante <= 2700
                    and not r.get('rescate_45m_activado')
                ):
                    users_pool = db_usuarios()
                    elegibles = [
                        u for u, info in users_pool.items()
                        if (
                            (info.get('rol') == 'cobrador' or 'procesar_retiros' in info.get('permisos', []))
                            and info.get('disponible', True)
                            and info.get('auto_asignable', False)
                        )
                    ]
                    if elegibles:
                        cargas = {c: 0 for c in elegibles}
                        for reg in regs:
                            asignado = reg.get('asignado_a')
                            if reg.get('estado') == 'activo' and asignado in cargas:
                                cargas[asignado] += 1
                        elegido = min(cargas, key=cargas.get)
                        r['asignado_a'] = elegido
                        r['asignacion_estado'] = 'asignado'
                        r['visto_por_cobrador'] = False
                        r['rescate_45m_activado'] = True
                        r.setdefault('historial', []).append(
                            f"[{hora_actual}] [Auto-Asignación 45m] Asignado automáticamente a {elegido} por tiempo crítico."
                        )
                        cambios_realizados = True
                        disparar_alerta_push(
                            elegido,
                            "¡CÓDIGO DE RESCATE (45m)! Se te auto-asignó un código urgente.",
                            f"Cliente {r.get('usuario')} — ${r.get('monto')} ({r.get('banco')}). ¡Priorízalo!",
                        )

                if 0 < tiempo_restante <= 600 and not r.get('notificado_vencimiento_10m'):
                    r['notificado_vencimiento_10m'] = True
                    cambios_realizados = True

                    destinatarios = [
                        u for u, info in usuarios_db.items()
                        if info.get('rol') in ['supremo', 'recaudador']
                    ]
                    asignado_a = r.get('asignado_a')
                    if asignado_a and asignado_a not in destinatarios:
                        destinatarios.append(asignado_a)

                    for destinatario in destinatarios:
                        mensaje_tg = f"⚠️ <b>¡CÓDIGO POR EXPIRAR! (10 min)</b> ⚠️\n\n💰 <b>Monto:</b> ${r.get('monto')}\n🏦 <b>Banco:</b> {str(r.get('banco')).upper()}\n👤 <b>Cliente:</b> {r.get('usuario')}\n\n<i>¡Corran, el tiempo se agota!</i>"
                        disparar_alerta_telegram(destinatario, mensaje_tg)

                if tiempo_ahora >= vencimiento:
                    r['estado'] = 'expirado'
                    r['historial'].append(f"[{hora_actual}] ❌ Expirado automáticamente (Tiempo agotado)")
                    # NUEVO: DETECTOR DE EXPIRACIONES FANTASMA
                    if 'timestamp_creacion' in r:
                        dias_desfase = (tiempo_ahora - r['timestamp_creacion']) / 86400
                        if dias_desfase >= 2:
                            from flask import request as req_context
                            req_obj = req_context if has_request_context() else None
                            guardar_log_seguridad('MEDIO', 'Anomalía del Sistema', f'⚠️ Expiración retrasada detectada: El código de {r.get("usuario")} expiró tras un salto temporal anormal de {round(dias_desfase)} días.', req_obj)
                    cambios_realizados = True
            elif esta_expirado(r.get('hora_limite'), r.get('fecha')):
                r['estado'] = 'expirado'
                r['historial'].append(f"[{hora_actual}] ❌ Expirado automáticamente (Tiempo agotado)")
                cambios_realizados = True

        # === NUEVO: ALERTA DE DEUDA PASADA 24 HORAS ===
        if not es_entorno_staging() and r['estado'] in ['fallido', 'fallido_revision', 'expirado'] and not r.get('notificado_deuda_1dia'):
            debe_notificar = False
            
            if 'timestamp_creacion' in r:
                if (tiempo_ahora - r['timestamp_creacion']) >= 86400: 
                    debe_notificar = True
            else:
                try:
                    creacion_dt = datetime.strptime(r['fecha'], "%d/%m/%Y %H:%M")
                    if (hora_ecuador() - creacion_dt).total_seconds() >= 86400:
                        debe_notificar = True
                except:
                    pass
            
            if debe_notificar:
                r['notificado_deuda_1dia'] = True
                cambios_realizados = True
                
                # Filtrar SOLO usuarios que tengan el permiso 'notificar_deuda'
                auditores = [u for u, info in usuarios_db.items() if 'notificar_deuda' in info.get('permisos', [])]
                
                for auditor in auditores:
                    disparar_alerta_push(auditor, "⚠️ Deuda Pendiente (24h)", f"El código de ${r.get('monto')} de {r.get('usuario')} lleva 1 día caído y no ha sido saldado.")
        # ===============================================
            
    for k, v in enlaces_db.items():
        if 'grupo' not in v:
            v['grupo'] = 'General'
            cambios_realizados = True
            
    if cambios_realizados:
        guardar_datos()

def ruta_por_rol(rol, usuario):
    # Obtenemos los permisos exactos que tiene el usuario en la sesión
    permisos = session.get('permisos', [])
    
    # 1. El Supremo siempre va a la pantalla principal
    if rol == 'supremo':
        return '/'
        
    # 2. Si el usuario tiene casillas marcadas, lo enviamos a la primera que tenga activa
    if 'crear_links' in permisos:
        return '/'
    elif 'gestionar_grupos' in permisos:
        return '/grupos'
    elif 'ver_retiros' in permisos:
        return '/admin'
    elif 'procesar_retiros' in permisos:
        return f'/trabajador/{usuario}'
    elif 'ver_reportes' in permisos:
        return '/reportes'
    elif 'gestionar_usuarios' in permisos:
        return '/usuarios'
    elif PERMISO_FICHAS in permisos:
        return '/reportes?vista=usuario'
        
    # 3. Rutas por defecto (Solo se usan si el usuario no tiene NINGUNA casilla marcada)
    if rol == 'recaudador': 
        return '/admin'
    if rol == 'cobrador': 
        return f'/trabajador/{usuario}'
    if rol in ['reportes', 'notificacion_deuda']: 
        return '/reportes'
        
    return '/'

def ruta_por_rol_simulador(rol, usuario):
    permisos = session.get('permisos', [])
    prefijo = '/pruebas'
    if rol == 'supremo':
        return f'{prefijo}/admin'
    if 'ver_retiros' in permisos:
        return f'{prefijo}/admin'
    if 'procesar_retiros' in permisos:
        return f'{prefijo}/trabajador/{usuario}'
    if rol == 'recaudador':
        return f'{prefijo}/admin'
    if rol == 'cobrador':
        return f'{prefijo}/trabajador/{usuario}'
    return f'{prefijo}/admin'

@app.route('/centro_seguridad')
def centro_seguridad():
    if session.get('rol') != 'supremo':
        return redirect(url_for('index'))
    return render_template('centro_seguridad.html', mi_usuario=session.get('usuario'), rol=session.get('rol'))

@app.route('/limpiar_logs_seguridad', methods=['POST'])
def limpiar_logs_seguridad():
    if session.get('rol') != 'supremo':
        return redirect(url_for('index'))
    archivo = obtener_archivo_log()
    try:
        with open(archivo, 'w', encoding='utf-8') as f:
            json.dump([], f, ensure_ascii=False, indent=4)
    except Exception:
        pass
    guardar_log_seguridad('BAJO', 'Sistema', 'Logs del día limpiados por el administrador.', request)
    flash('✅ Registros de seguridad limpiados.', 'success')
    return redirect(url_for('centro_seguridad'))

@app.route('/')
def index():
    if 'usuario' not in session: return redirect(url_for('login'))
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos:
        flash('No tienes permiso para ver los links.', 'error')
        return redirect(ruta_por_rol(session.get('rol'), session.get('usuario')))
        
    horario = recepcion_codigos_abierta()
    # Cargar el estado de los bancos (si no existe, por defecto todos activos)
    bancos_activos = sistema_config.get('bancos_activos', {'pichincha': True, 'guayaquil': True, 'produbanco': True})
    
    # La exportación conserva la base completa, sin limitarse a la página visible.
    if request.args.get('exportar') == '1':
        return jsonify(filas=[
            [data.get('usuario', ''), request.host_url + 'retiro/' + token,
             data.get('grupo', ''), data.get('fecha', '')]
            for token, data in enlaces_db.items()
        ])

    filtro_cliente = request.args.get('cliente', '').strip()
    busqueda = filtro_cliente.casefold()
    enlaces_filtrados = [
        (token, data) for token, data in enlaces_db.items()
        if not busqueda or busqueda in ' '.join(str(valor or '') for valor in (
            data.get('usuario'), request.host_url + 'retiro/' + token,
            data.get('grupo'), data.get('fecha'))).casefold()
    ]
    total_usuarios = len(enlaces_filtrados)
    paginas = max(1, (total_usuarios + 9) // 10)
    try:
        pagina = max(1, int(request.args.get('pagina', '1')))
    except (TypeError, ValueError):
        pagina = 1
    pagina = min(pagina, paginas)
    inicio = (pagina - 1) * 10

    def url_pagina(numero):
        return request.path + '?' + urlencode(dict(cliente=filtro_cliente, pagina=numero))

    numeros_visibles = (range(1, paginas + 1) if paginas <= 7 else
                        sorted({1, paginas, *range(max(1, pagina - 2), min(paginas, pagina + 2) + 1)}))
    paginacion_usuarios = dict(
        pagina=pagina, paginas=paginas, total_usuarios=total_usuarios,
        desde=inicio + 1 if total_usuarios else 0, hasta=min(inicio + 10, total_usuarios),
        paginas_visibles=[dict(numero=n, url=url_pagina(n)) for n in numeros_visibles],
        anterior_url=url_pagina(pagina - 1) if pagina > 1 else None,
        siguiente_url=url_pagina(pagina + 1) if pagina < paginas else None)

    return render_template('index.html', enlaces=dict(enlaces_filtrados[inicio:inicio + 10]),
                           filtro_cliente=filtro_cliente, paginacion_usuarios=paginacion_usuarios,
                           mi_usuario=session['usuario'], rol=session.get('rol'), base_url=request.host_url,
                           grupos=grupos_creados, horario_activo=horario, bancos_activos=bancos_activos)

@app.route('/api/historial_cliente/<path:usuario>')
def api_historial_cliente(usuario):
    """Historial absoluto de movimientos del cliente para estado de cuenta en index."""
    if 'usuario' not in session:
        return jsonify({'error': 'No autorizado'}), 403
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos:
        return jsonify({'error': 'No autorizado'}), 403

    usuario_buscar = (usuario or '').strip()
    if not usuario_buscar:
        return jsonify([])

    resultados = []
    for r in registros:
        if r.get('estado') == 'papelera':
            continue
        if usuario_buscar in r.get('usuario', ''):
            resultados.append({
                'id': r.get('id'),
                'fecha': r.get('fecha', ''),
                'banco': r.get('banco') or '',
                'monto': r.get('monto') or '',
                'estado': r.get('estado') or '',
                'asignado_a': r.get('asignado_a'),
                'imagen': r.get('imagen', ''),
                'imagen_fallo': r.get('imagen_fallo', ''),
            })

    resultados.sort(
        key=lambda x: x['id'] if isinstance(x.get('id'), (int, float)) else 0,
        reverse=True,
    )
    return jsonify(resultados)

# 2. AGREGA ESTA NUEVA RUTA PARA EL INTERRUPTOR
@app.route('/toggle_horario', methods=['POST'])
def toggle_horario():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: 
        return redirect(url_for('login'))
        
    ahora = hora_ecuador()
    if not dentro_horario_atencion(ahora):
        flash('🔴 Horario CERRADO automáticamente. Lunes a viernes de 09:00 a 20:00; sábado de 09:00 a 18:00. Domingo cerrado (hora de Ecuador).', 'error')
        return redirect(url_for('index'))

    config_anterior = sistema_config.copy()
    sistema_config['horario_activo'] = not recepcion_codigos_abierta(ahora)
    if sistema_config['horario_activo']:
        sistema_config.pop('horario_cierre_manual_fecha', None)
    else:
        sistema_config['horario_cierre_manual_fecha'] = ahora.strftime('%Y-%m-%d')
    if not guardar_datos():
        sistema_config.clear()
        sistema_config.update(config_anterior)
        flash('No se pudo guardar el cambio de horario. Intenta de nuevo.', 'error')
        return redirect(url_for('index'))
    
    if sistema_config['horario_activo']:
        flash('🟢 Horario ABIERTO. Los clientes ya pueden enviar códigos.', 'success')
    else:
        flash('🔴 Horario CERRADO. Formularios de clientes bloqueados.', 'error')
    return redirect(url_for('index'))
@app.route('/toggle_banco', methods=['POST'])
def toggle_banco():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: 
        return redirect(url_for('login'))
        
    banco = request.form.get('banco')
    if 'bancos_activos' not in sistema_config:
        sistema_config['bancos_activos'] = {'pichincha': True, 'guayaquil': True, 'produbanco': True}
        
    if banco in sistema_config['bancos_activos']:
        # Invierte el valor (True a False, o False a True)
        sistema_config['bancos_activos'][banco] = not sistema_config['bancos_activos'][banco]
        guardar_datos()
        
        estado = "ACTIVADO" if sistema_config['bancos_activos'][banco] else "DESACTIVADO (FUERA DE SERVICIO)"
        if sistema_config['bancos_activos'][banco]:
            flash(f'✅ Banco {banco.capitalize()} {estado}.', 'success')
        else:
            flash(f'🚫 Banco {banco.capitalize()} {estado}.', 'error')
            
    return redirect(url_for('index'))

@app.route('/editar_link', methods=['POST'])
def editar_link():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: return redirect(url_for('login'))
    viejo_token = request.form.get('token')
    nuevo_usuario = request.form.get('usuario')
    nuevo_grupo = request.form.get('grupo', 'General')
    if not viejo_token or viejo_token not in enlaces_db:
        flash('Enlace no encontrado.', 'error')
        return redirect(url_for('index'))
    if not nuevo_usuario or not nuevo_usuario.strip():
        flash('El nombre de usuario no puede estar vacío.', 'error')
        return redirect(url_for('index'))
    nuevo_usuario = nuevo_usuario.strip()
    nuevo_token = nuevo_usuario.replace(' ', '-')
    nuevo_grupo = nuevo_grupo.strip()
    if nuevo_token != viejo_token and nuevo_token in enlaces_db:
        flash('Ya existe un cliente con ese nombre.', 'error')
        return redirect(url_for('index'))
    datos = enlaces_db[viejo_token]
    datos['usuario'] = nuevo_usuario
    datos['grupo'] = nuevo_grupo
    if nuevo_token != viejo_token:
        enlaces_db[nuevo_token] = datos
        del enlaces_db[viejo_token]
    if nuevo_grupo != 'General' and nuevo_grupo not in grupos_creados:
        grupos_creados.append(nuevo_grupo)
        
    guardar_datos()
    flash(f'✅ Cliente "{nuevo_usuario}" actualizado correctamente.', 'success')
    return redirect(url_for('index'))

@app.route('/eliminar_link', methods=['POST'])
def eliminar_link():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: return redirect(url_for('login'))
    token = request.form.get('token')
    if token in enlaces_db:
        usuario_borrado = enlaces_db[token]['usuario']
        del enlaces_db[token]
        guardar_datos()
        flash(f'🗑️ El cliente "{usuario_borrado}" y su enlace han sido eliminados.', 'success')
    else:
        flash('Error: El cliente no existe.', 'error')
    return redirect(url_for('index'))

@app.route('/grupos')
def vista_grupos():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    
    # LIMPIEZA AUTOMÁTICA: Borramos las carpetas "Activaciones" que se hayan creado por error antes
    global grupos_creados
    grupos_creados = [g for g in grupos_creados if not g.startswith('Activaciones')]
    guardar_datos()
    
    grupos_validos = [g for g in grupos_creados if g != 'General']
    usuarios_por_grupo = {g: [] for g in grupos_validos}
    todos = sorted(list(set(data['usuario'] for data in enlaces_db.values())))
    
    for token, data in enlaces_db.items():
        g = data.get('grupo', 'General')
        if g in usuarios_por_grupo: 
            usuarios_por_grupo[g].append({'token': token, 'data': data})
            
    return render_template('grupos.html', grupos=grupos_validos, usuarios_por_grupo=usuarios_por_grupo, todos_los_usuarios=todos, mi_usuario=session['usuario'], rol=session.get('rol'), base_url=request.host_url)

@app.route('/crear_grupo_vacio', methods=['POST'])
def crear_grupo_vacio():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    nombre = request.form.get('nombre_grupo')
    if nombre and nombre.strip() != 'General' and nombre.strip() not in grupos_creados:
        grupos_creados.append(nombre.strip())
        guardar_datos()
        flash(f'✅ Grupo "{nombre}" creado.', 'success')
    return redirect(url_for('vista_grupos'))

@app.route('/renombrar_grupo', methods=['POST'])
def renombrar_grupo():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    viejo_nombre = request.form.get('viejo_nombre')
    nuevo_nombre = request.form.get('nuevo_nombre')
    if not viejo_nombre or not nuevo_nombre or not nuevo_nombre.strip() or nuevo_nombre.strip() == 'General':
        flash('Nombre de grupo inválido.', 'error')
        return redirect(url_for('vista_grupos'))
    nuevo_nombre = nuevo_nombre.strip()
    if nuevo_nombre in grupos_creados:
        flash('Ya existe un grupo con ese nombre. Elige otro.', 'error')
        return redirect(url_for('vista_grupos'))
    if viejo_nombre in grupos_creados:
        idx = grupos_creados.index(viejo_nombre)
        grupos_creados[idx] = nuevo_nombre
    count = 0
    for token, data in enlaces_db.items():
        if data.get('grupo') == viejo_nombre:
            data['grupo'] = nuevo_nombre
            count += 1
            
    guardar_datos()
    flash(f'✅ Grupo renombrado a "{nuevo_nombre}". Se actualizaron {count} clientes.', 'success')
    return redirect(url_for('vista_grupos'))

@app.route('/quitar_de_grupo', methods=['POST'])
def quitar_de_grupo():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    token = request.form.get('token')
    if token in enlaces_db:
        usuario = enlaces_db[token]['usuario']
        enlaces_db[token]['grupo'] = 'General'
        guardar_datos()
        flash(f'✅ Usuario {usuario} removido del grupo.', 'success')
    return redirect(url_for('vista_grupos'))

@app.route('/quick_add_grupo', methods=['POST'])
def quick_add_grupo():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    usuario = request.form.get('usuario')
    grupo = request.form.get('grupo')
    if not usuario or not grupo:
        flash('Faltan datos.', 'error')
        return redirect(url_for('vista_grupos'))
    token = usuario.strip().replace(' ', '-')
    if token in enlaces_db:
        enlaces_db[token]['grupo'] = grupo 
        flash(f'✅ El usuario {usuario} fue movido a este grupo.', 'success')
    else:
        enlaces_db[token] = { 
            'usuario': usuario.strip(),
            'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"),
            'grupo': grupo
        }
        flash(f'✅ Nuevo cliente {usuario} creado y añadido al grupo.', 'success')
        
    guardar_datos()
    return redirect(url_for('vista_grupos'))

@app.route('/agrupar_bulk', methods=['POST'])
def agrupar_bulk():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: return redirect(url_for('login'))
    tokens = request.form.getlist('tokens') 
    grupo_destino = request.form.get('grupo_destino')
    nuevo_grupo = request.form.get('nuevo_grupo')
    destino = grupo_destino
    if nuevo_grupo and nuevo_grupo.strip() and nuevo_grupo.strip() != 'General':
        destino = nuevo_grupo.strip()
        if destino not in grupos_creados:
            grupos_creados.append(destino)
    if not destino:
        flash('Debes seleccionar o escribir un grupo destino válido.', 'error')
        return redirect(url_for('index'))
    count = 0
    for t in tokens:
        if t in enlaces_db:
            enlaces_db[t]['grupo'] = destino
            count += 1
            
    guardar_datos()
    flash(f'✅ {count} clientes movidos al grupo "{destino}".', 'success')
    return redirect(url_for('index'))

def generar_token_seguro(nombre):
    """Convierte un nombre de cliente en slug seguro para rutas /retiro/<token>."""
    texto = (nombre or '').strip().lower()
    texto = re.sub(r'[^a-z0-9]+', '-', texto)
    texto = re.sub(r'-+', '-', texto).strip('-')
    return texto

@app.route('/crear_link', methods=['GET', 'POST'])
def crear_link():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: 
        return redirect(url_for('login'))
        
    if request.method == 'POST':
        usuario = request.form.get('usuario_cliente', '').strip()
        grupo = request.form.get('grupo_usuario', 'General').strip()

        if not usuario:
            flash('El nombre del cliente no puede estar vacío.', 'error')
            return redirect(url_for('crear_link'))

        nuevo_token = generar_token_seguro(usuario)
        if not nuevo_token:
            flash('El nombre del cliente no generó un enlace válido.', 'error')
            return redirect(url_for('crear_link'))

        if nuevo_token in enlaces_db:
            flash(f'Ya existe un link con el token "{nuevo_token}". No se sobrescribió.', 'error')
            return redirect(url_for('crear_link'))
        
        enlaces_db[nuevo_token] = {
            'usuario': usuario, 
            'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"), 
            'grupo': grupo
        }
        
        # REGLA ESTRICTA: Si es una etiqueta de "Activaciones", NO se crea carpeta en Mis Grupos
        if grupo != 'General' and not grupo.startswith('Activaciones') and grupo not in grupos_creados:
            grupos_creados.append(grupo)
            
        guardar_datos()
        flash(f'✅ Link para "{usuario}" creado.', 'success')
        return redirect(url_for('index'))
        
    return render_template('crear_link.html', mi_usuario=session['usuario'], rol=session.get('rol'), grupos=grupos_creados)

@app.route('/importar_links', methods=['POST'])
def importar_links():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'crear_links' not in mis_permisos: return redirect(url_for('login'))
    archivo = request.files.get('archivo_csv')
    if not archivo or archivo.filename == '':
        flash('No se seleccionó ningún archivo.', 'error')
        return redirect(url_for('index'))
    try:
        raw_data = archivo.stream.read()
        try:
            contenido = raw_data.decode("utf-8-sig")
        except UnicodeDecodeError:
            contenido = raw_data.decode("latin-1")
        lineas = contenido.splitlines()
        contador = 0
        for linea in lineas:
            linea = linea.strip()
            if not linea:
                continue
            partes = linea.replace(';', ',').split(',')
            usuario_cliente = partes[0].strip()
            if not usuario_cliente or usuario_cliente.lower() in ['usuario', 'cliente', 'nombre']:
                continue
            token = generar_token_seguro(usuario_cliente)
            if not token:
                continue
            if token in enlaces_db:
                continue
            enlaces_db[token] = {
                'usuario': usuario_cliente,
                'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"),
                'grupo': 'General'
            }
            contador += 1
        guardar_datos()
        flash(f'✅ ¡Importación exitosa! Se generaron {contador} links nuevos.', 'success')
    except Exception as e:
        flash(f'Hubo un error técnico al leer el archivo: {str(e)}', 'error')
    return redirect(url_for('index'))

@app.route('/retiro/<token>', methods=['GET', 'POST'])
def retiro(token):
    link_data = enlaces_db.get(token)
    if not link_data: return "Enlace Inválido", 404
    
    horario = recepcion_codigos_abierta()
    bancos_activos = sistema_config.get('bancos_activos', {'pichincha': True, 'guayaquil': True, 'produbanco': True})
    
    if request.method == 'POST' and horario:
        banco_seleccionado = request.form.get('banco')
        if banco_seleccionado and not bancos_activos.get(banco_seleccionado, True):
            return _rechazar_procesar_formulario_retiro(request, 'El banco seleccionado está fuera de servicio.', estado=403)
        return procesar_formulario_retiro(request, [link_data['usuario']])
        
    return render_template('formulario.html', usuario_pre=link_data['usuario'], es_grupo=False, form_action=url_for('retiro', token=token), recibo=session.pop('recibo_retiro', None), horario_activo=horario, bancos_activos=bancos_activos), (403 if request.method == 'POST' else 200)
@app.route('/retiro_grupo/<grupo>', methods=['GET', 'POST'])
def retiro_grupo(grupo):
    if grupo == 'General' or grupo not in grupos_creados: return "Grupo Inválido", 404
    usuarios_del_grupo = [data['usuario'] for data in enlaces_db.values() if data.get('grupo') == grupo]
    
    horario = recepcion_codigos_abierta()
    bancos_activos = sistema_config.get('bancos_activos', {'pichincha': True, 'guayaquil': True, 'produbanco': True})
    
    if request.method == 'POST' and horario:
        banco_seleccionado = request.form.get('banco')
        if banco_seleccionado and not bancos_activos.get(banco_seleccionado, True):
            return _rechazar_procesar_formulario_retiro(request, 'El banco seleccionado está fuera de servicio.', estado=403)
        seleccionados = request.form.getlist('usuarios_magis')
        if not seleccionados or len(set(seleccionados)) != len(seleccionados) or any(u not in usuarios_del_grupo for u in seleccionados):
            return _rechazar_procesar_formulario_retiro(request, 'Selecciona clientes válidos del grupo.')
        return procesar_formulario_retiro(request, seleccionados)
        
    return render_template('formulario.html', es_grupo=True, nombre_grupo=grupo, usuarios_grupo=usuarios_del_grupo, form_action=url_for('retiro_grupo', grupo=grupo), recibo=session.pop('recibo_retiro', None), horario_activo=horario, bancos_activos=bancos_activos), (403 if request.method == 'POST' else 200)

def mapear_banco_desde_ocr(banco_raw):
    b = (banco_raw or '').lower()
    if 'pichincha' in b:
        return 'pichincha'
    if 'guayaquil' in b:
        return 'guayaquil'
    if 'produbanco' in b:
        return 'produbanco'
    return b.strip() or 'otro'

def mapear_codigos_desde_ocr(banco, datos_ia):
    codigo_recibido = clave_retiro = clave_envio = codigo_seguridad = ''
    clave = datos_ia.get('CLAVE_RETIRO', '')
    envio = datos_ia.get('CLAVE_ENVIO', '')
    if banco in ('pichincha', 'produbanco'):
        codigo_recibido = clave
    elif banco == 'guayaquil':
        clave_retiro = clave
        clave_envio = envio
    else:
        codigo_seguridad = clave
    return codigo_recibido, clave_retiro, clave_envio, codigo_seguridad

def guardar_comprobantes_desde_bytes(items):
    nombres_imagenes = []
    for img_bytes, filename in items:
        if not filename:
            continue
        nombre = secure_filename(f"{hora_ecuador().strftime('%Y%m%d%H%M%S')}_{filename}")
        with open(os.path.join(app.config['UPLOAD_FOLDER'], nombre), 'wb') as f:
            f.write(img_bytes)
        nombres_imagenes.append(nombre)
    return ",".join(nombres_imagenes) if nombres_imagenes else None

def insertar_registro_retiro(banco, celular, cedula, monto_total_str, codigo_recibido, clave_retiro, clave_envio, codigo_seguridad, str_imagenes, lista_usuarios, origen_historial='Creado por Cliente', req=None, referencia_externa=None, origen_socio=None, es_prueba=False):
    import hashlib

    # Última barrera común a todos los orígenes, antes de crear IDs, asignar o notificar.
    error = error_datos_retiro(banco, monto_total_str, codigo_recibido, clave_retiro, clave_envio,
                               sistema_config.get('bancos_activos', {}))
    if error:
        return None, error
    monto_validado = importe_retiro(monto_total_str)
    monto_total_str = format(monto_validado, '.2f')
    regs = db_registros()
    if es_entorno_staging():
        es_prueba = True

    tiempo_creacion = time.time()

    horas_expiracion = 12 if banco == 'guayaquil' else 3
    tiempo_expiracion = tiempo_creacion + (horas_expiracion * 3600)

    # Solo los códigos validados llegan aquí. No emitir una transacción sin claves.
    detalles = {'codigo_pichincha': codigo_recibido, 'guayaquil_retiro': clave_retiro,
                'guayaquil_envio': clave_envio, 'seguridad': codigo_seguridad}
    codigos_unidos = ''.join(valor or '' for valor in detalles.values()).strip()
    hash_input = f"{monto_total_str}-{codigos_unidos}-{int(tiempo_creacion)}".encode('utf-8')
    transaccion_id = f"TRX-{hashlib.md5(hash_input).hexdigest()[:8].upper()}"

    # Evitar un doble envío del mismo código y monto durante diez minutos.
    for r in regs:
        if r.get('banco') != banco or tiempo_creacion - (r.get('timestamp_creacion') or 0) >= 600:
            continue
        anteriores = r.get('detalles') or {}
        if importe_retiro(r.get('monto')) == monto_validado and all(
            anteriores.get(k, '') == v for k, v in detalles.items()
        ):
            return None, 'duplicado'

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    asignado_a_quien = None
    asignacion_estado = 'no_asignado'

    is_split = len(lista_usuarios) > 1
    usuarios_juntos = " + ".join(lista_usuarios)
    historial_inicial = []

    if is_split:
        detalles_desglose = []
        for u in lista_usuarios:
            monto_u = req.form.get(f'monto_usuario_{u}', '0.00') if req else '0.00'
            detalles_desglose.append(f"${monto_u} a {u}")
        texto_desglose = " | ".join(detalles_desglose)
        historial_inicial.append(f"[{hora_actual}] {origen_historial} (Múltiple: {texto_desglose})")
    else:
        historial_inicial.append(f"[{hora_actual}] {origen_historial}")

    if es_prueba:
        historial_inicial.insert(0, f"[{hora_actual}] 🧪 CÓDIGO DE PRUEBA — No es dinero real (Staging ERP)")

    if cliente_tiene_deuda_firme(usuarios_juntos, regs):
        historial_inicial.append(
            f"[{hora_actual}] ⚠️ Cliente con deuda firme previa — el código se procesa con normalidad."
        )
        guardar_log_seguridad('MEDIO', 'Alerta Operativa', f'⚠️ El cliente {usuarios_juntos} envió un código pero tiene DEUDA FIRME.', req)

    if sistema_config['auto_asignar']:
        cobradores = [u for u, info in db_usuarios().items() if info['rol'] == 'cobrador' or 'procesar_retiros' in info.get('permisos', [])]
        if cobradores:
            cargas = {c: 0 for c in cobradores}
            for r in regs:
                if r['estado'] == 'activo' and r['asignado_a'] in cargas:
                    cargas[r['asignado_a']] += 1
            mejor_cobrador = min(cargas, key=cargas.get)
            asignado_a_quien = mejor_cobrador
            asignacion_estado = 'asignado'
            historial_inicial.append(f"[{hora_actual}] 👤 Asignado a {mejor_cobrador.capitalize()} (Robot)")

    nuevo_registro = {
        'id': int(time.time() * 1000) + random.randint(1, 999),
        'transaccion_id': transaccion_id,
        'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"),
        'banco': banco,
        'celular': celular,
        'cedula': cedula,
        'monto': monto_total_str,
        'usuario': usuarios_juntos,
        'hora_limite': '',
        'expira_timestamp': tiempo_expiracion,
        'timestamp_creacion': tiempo_creacion,
        'detalles': detalles,
        'imagen': str_imagenes,
        'asignado_a': asignado_a_quien,
        'asignacion_estado': asignacion_estado,
        'estado': 'activo',
        'historial': historial_inicial,
        'liquidado': False,
        'notificado_vencimiento_10m': False,
    }

    if referencia_externa is not None and str(referencia_externa).strip():
        nuevo_registro['referencia_externa'] = str(referencia_externa).strip()
    if origen_socio:
        nuevo_registro['origen_socio'] = origen_socio
    nuevo_registro['es_prueba'] = es_prueba
    if es_prueba:
        nuevo_registro['codigo_prueba'] = True
    nuevo_registro['alerta_deuda_firme'] = cliente_tiene_deuda_firme(usuarios_juntos, regs)
    if es_entorno_staging():
        nuevo_registro['entorno_staging'] = True

    if not es_prueba:
        nuevo_registro['clientes_ficha'] = identidades_nuevas(lista_usuarios, origen_socio)
        if not origen_socio:
            nuevo_registro['clientes_ficha'] = [i for i in nuevo_registro['clientes_ficha']
                if sum(e.get('usuario') == i['usuario'] for e in enlaces_db.values()) <= 1]

    regs.insert(0, nuevo_registro)
    if guardar_datos() is False:
        # No mantener un retiro fantasma si falló la escritura en disco o en la base.
        regs.remove(nuevo_registro)
        return None, 'No se pudo guardar el retiro. Vuelve a intentarlo.'

    if not es_entorno_staging():
        mensaje_nuevo = (
            f"🚨 <b>NUEVO CÓDIGO INGRESADO</b> 🚨\n\n"
            f"💰 <b>Monto:</b> ${_escapar_html_telegram(monto_total_str)}\n"
            f"🏦 <b>Banco:</b> {_escapar_html_telegram(banco.upper())}\n"
            f"👤 <b>Cliente:</b> {_escapar_html_telegram(usuarios_juntos)}\n\n"
            f"<i>Revisa el panel para asignarlo.</i>"
        )
        try:
            for jefe in obtener_jefes_con_telegram():
                disparar_telegram_chat_id(jefe['telegram_id'], mensaje_nuevo, etiqueta=jefe.get('username', 'jefe'))
        except Exception as e:
            print(f"Error al notificar nuevo código a jefes: {e}")

        if asignado_a_quien:
            ahora = hora_ecuador()
            users_db = db_usuarios()
            nombre_trabajador_asignado = (users_db.get(asignado_a_quien) or {}).get('nombre') or asignado_a_quien
            mensaje_ticket = (
                f"🏃 <b>¡NUEVO RETIRO ASIGNADO!</b> 🏃\n\n"
                f"💰 <b>Monto:</b> ${_escapar_html_telegram(monto_total_str)}\n"
                f"🏦 <b>Banco:</b> {_escapar_html_telegram(banco.upper())}\n"
                f"📅 <b>Fecha:</b> {ahora.strftime('%d/%m/%Y')}\n"
                f"⏰ <b>Hora:</b> {ahora.strftime('%I:%M %p')}\n\n"
                f"⏳ <i>¡Abre tu bandeja rápido antes de que expire!</i>"
            )
            disparar_alerta_telegram(asignado_a_quien, mensaje_ticket)

            # --- INICIO DE NOTIFICACIÓN A JEFES ---
            try:
                mensaje_jefes = (
                    f"✅ <b>ASIGNACIÓN CONFIRMADA</b> ✅\n\n"
                    f"💰 <b>Monto:</b> ${_escapar_html_telegram(monto_total_str)}\n"
                    f"🏦 <b>Banco:</b> {_escapar_html_telegram(banco.upper())}\n"
                    f"👤 <b>Cliente:</b> {_escapar_html_telegram(usuarios_juntos)}\n"
                    f"➡️ <b>Asignado a:</b> {_escapar_html_telegram(str(nombre_trabajador_asignado).capitalize())}"
                )
                for jefe in obtener_jefes_con_telegram():
                    if jefe.get('username') == asignado_a_quien:
                        continue
                    disparar_telegram_chat_id(jefe['telegram_id'], mensaje_jefes, etiqueta=jefe.get('username', 'jefe'))
            except Exception as e:
                print(f"Error al enviar confirmación a jefes: {e}")
            # --- FIN DE NOTIFICACIÓN A JEFES ---

    return transaccion_id, None

@app.route('/widget_retiro', methods=['GET', 'POST'])
def widget_retiro():
    return vista_widget_retiro(form_action=url_for('widget_retiro'))

@app.route('/pruebas/widget_retiro', methods=['GET', 'POST'])
def widget_retiro_pruebas():
    """Widget de staging para tráfico de prueba del ERP socio — aislado y marcado visualmente."""
    return vista_widget_retiro(
        form_action=url_for('widget_retiro_pruebas'),
        forzar_codigo_prueba=True,
    )

def vista_widget_retiro(form_action=None, forzar_codigo_prueba=False):
    horario = recepcion_codigos_abierta()
    bancos_activos = sistema_config.get('bancos_activos', {'pichincha': True, 'guayaquil': True, 'produbanco': True})

    token = request.args.get('token', request.form.get('token', '')).strip()
    usuario_param = request.args.get('usuario', request.form.get('usuario', '')).strip()

    if token and token in enlaces_db:
        usuario_widget = enlaces_db[token]['usuario']
    elif usuario_param:
        usuario_widget = usuario_param
    else:
        usuario_widget = 'Widget-Externo'

    if request.method == 'GET':
        cliente_externo = request.args.get('cliente', 'Desconocido')
        referencia_externa = request.args.get('referencia_externa', '').strip()
        # Producción (/widget_retiro): siempre modo real. Staging fuerza prueba vía forzar_codigo_prueba.
        modo_prueba = 'prueba' if forzar_codigo_prueba else 'real'
        return render_template('widget_retiro.html', usuario=usuario_widget, token=token, horario_activo=horario, bancos_activos=bancos_activos, cliente_externo=cliente_externo, referencia_externa=referencia_externa, modo_prueba=modo_prueba, form_action=form_action, es_codigo_prueba=forzar_codigo_prueba)

    referencia_externa = (request.form.get('referencia_externa') or request.args.get('referencia_externa') or '').strip()
    modo_prueba = 'prueba' if forzar_codigo_prueba else 'real'
    nombre_cliente = request.form.get('cliente_externo', 'Desconocido')
    cliente_externo = nombre_cliente

    # === ETIQUETAS VISUALES PARA LA BANDEJA Y EL HISTORIAL ===
    if forzar_codigo_prueba or es_entorno_staging() or modo_prueba == 'prueba':
        usuario_registro = f"🔴 [PRUEBA] {usuario_widget.upper()} - {cliente_externo}"
        es_prueba = True
        origen = '🔴 CÓDIGO DE PRUEBA (Staging)'
    else:
        usuario_registro = f"WIDGET - {nombre_cliente}"
        es_prueba = False
        origen = 'Creado por Widget Externo'

    if not horario:
        return render_template('widget_retiro.html', usuario=usuario_widget, token=token, horario_activo=horario, bancos_activos=bancos_activos, cliente_externo=cliente_externo, referencia_externa=referencia_externa, modo_prueba=modo_prueba, form_action=form_action, es_codigo_prueba=forzar_codigo_prueba, error='Sistema fuera de horario.'), 403

    banco_seleccionado = request.form.get('banco')
    if banco_seleccionado and not bancos_activos.get(banco_seleccionado, True):
        return _rechazar_procesar_formulario_retiro(
            request, 'El banco seleccionado está fuera de servicio.', modo_widget=True,
            modo_prueba=modo_prueba, form_action=form_action, estado=403)

    # Se envía el origen modificado a la función principal de guardado
    return procesar_formulario_retiro(
        request, [usuario_registro], modo_widget=True, origen_historial=origen, es_prueba=es_prueba,
        modo_prueba=modo_prueba, form_action=form_action,
    )

EXTENSIONES_COMPROBANTE_PERMITIDAS = {'.png', '.jpg', '.jpeg', '.webp'}


def _extension_comprobante_valida(filename):
    ext = os.path.splitext(filename or '')[1].lower()
    return ext in EXTENSIONES_COMPROBANTE_PERMITIDAS


def _registrar_rechazo_retiro(mensaje):
    # Evitar que la auditoría genérica anote este mismo intento como envío exitoso.
    g.retiro_rechazado = True
    guardar_log_seguridad('MEDIO', 'Retiro rechazado', mensaje, request)


def _rechazar_ticket_socio(mensaje, estado=400):
    _registrar_rechazo_retiro(mensaje)
    return jsonify({'error': mensaje}), estado


def _rechazar_procesar_formulario_retiro(req, mensaje, modo_widget=False, modo_prueba='real', form_action=None, estado=400):
    _registrar_rechazo_retiro(mensaje)
    horario = recepcion_codigos_abierta()
    bancos_activos = sistema_config.get('bancos_activos', {})
    if modo_widget:
        token = req.args.get('token', req.form.get('token', '')).strip()
        usuario_widget = enlaces_db.get(token, {}).get('usuario') or req.args.get('usuario') or req.form.get('usuario', 'Widget-Externo')
        cliente_externo = req.form.get('cliente_externo') or req.args.get('cliente', 'Desconocido')
        referencia_externa = (req.form.get('referencia_externa') or req.args.get('referencia_externa') or '').strip()
        return render_template(
            'widget_retiro.html',
            usuario=usuario_widget,
            token=token,
            horario_activo=horario,
            bancos_activos=bancos_activos,
            cliente_externo=cliente_externo,
            referencia_externa=referencia_externa,
            modo_prueba=modo_prueba,
            form_action=form_action,
            es_codigo_prueba=modo_prueba == 'prueba',
            error_retiro=mensaje,
        ), estado
    # Reconstruir el formulario desde el enlace, sin confiar en identificadores del envío.
    grupo = req.view_args.get('grupo')
    usuario = enlaces_db.get(req.view_args.get('token'), {}).get('usuario')
    miembros = [d['usuario'] for d in enlaces_db.values() if d.get('grupo') == grupo] if grupo else []
    return render_template(
        'formulario.html', es_grupo=bool(grupo), nombre_grupo=grupo, usuarios_grupo=miembros,
        usuario_pre=usuario, form_action=url_for(req.endpoint, **req.view_args), recibo=None,
        horario_activo=horario, bancos_activos=bancos_activos, error_retiro=mensaje,
    ), estado


def validar_codigos_manuales_retiro(req, banco):
    """Valida los campos editables; conserva los códigos extraídos de una foto."""
    campos = {
        'pichincha': [('codigo_recibido', 'El código de Pichincha')],
        'guayaquil': [('clave_envio', 'El código de envío de Guayaquil'),
                      ('clave_retiro', 'El código de retiro de Guayaquil')],
    }.get(banco, [])
    hay_foto = any(img and img.filename for img in req.files.getlist('comprobante'))
    declarados = req.form.get('campos_manuales')
    manuales = set(declarados.split(',')) if declarados is not None else None
    for campo, etiqueta in campos:
        if not hay_foto or manuales is None or campo in manuales:
            if not re.fullmatch(r'[0-9]{4}', req.form.get(campo, '')):
                return f'{etiqueta} debe tener exactamente 4 dígitos, sin letras ni espacios.'
    return None


def procesar_formulario_retiro(req, usuarios, modo_widget=False, origen_historial=None, es_prueba=False, modo_prueba='real', form_action=None):
    referencia_externa = (req.form.get('referencia_externa') or req.args.get('referencia_externa') or '').strip() or None
    if origen_historial is None:
        origen_historial = 'Creado por Cliente'

    banco = req.form.get('banco')
    celular = req.form.get('celular', '')
    cedula = req.form.get('cedula', '')
    monto_total_str = req.form.get('monto')

    codigo_recibido = req.form.get('codigo_recibido', '')
    clave_retiro = req.form.get('clave_retiro', '')
    clave_envio = req.form.get('clave_envio', '')
    codigo_seguridad = req.form.get('codigo_seguridad', '')

    def rechazar(mensaje, estado=400):
        return _rechazar_procesar_formulario_retiro(
            req, mensaje, modo_widget=modo_widget, modo_prueba=modo_prueba,
            form_action=form_action, estado=estado,
        )

    # Validar también cuando el navegador no envía ningún campo.
    error = error_datos_retiro(banco, monto_total_str, codigo_recibido, clave_retiro, clave_envio,
                               sistema_config.get('bancos_activos', {}))
    if error:
        return rechazar(error)
    error_codigo = validar_codigos_manuales_retiro(req, banco)
    if error_codigo:
        return rechazar(error_codigo)

    monto_total = importe_retiro(monto_total_str)
    monto_total_str = format(monto_total, '.2f')
    is_split = len(usuarios) > 1
    if is_split:
        desglose = [importe_retiro(req.form.get(f'monto_usuario_{u}')) for u in usuarios]
        if None in desglose:
            return rechazar('Ingresa un monto válido mayor a cero para cada cliente seleccionado.')
        if sum(desglose) != monto_total:
            return rechazar('La suma de los montos por cliente debe coincidir con el total del retiro.')

    imagenes = [img for img in req.files.getlist('comprobante') if img and img.filename]
    if any(not _extension_comprobante_valida(img.filename) for img in imagenes):
        return rechazar('Solo se permiten imágenes en formato PNG, JPG, JPEG o WEBP.')
    nombres_imagenes = []
    for img in imagenes:
        nombre = secure_filename(f"{hora_ecuador().strftime('%Y%m%d%H%M%S')}_{img.filename}")
        img.save(os.path.join(app.config['UPLOAD_FOLDER'], nombre))
        nombres_imagenes.append(nombre)
    str_imagenes = ",".join(nombres_imagenes) if nombres_imagenes else None

    transaccion_id, error = insertar_registro_retiro(
        banco, celular, cedula, monto_total_str,
        codigo_recibido, clave_retiro, clave_envio, codigo_seguridad,
        str_imagenes, usuarios,
        origen_historial=origen_historial,
        req=req,
        referencia_externa=referencia_externa,
        origen_socio='alex' if modo_widget else None,
        es_prueba=es_prueba
    )

    if error == 'duplicado':
        _registrar_rechazo_retiro('Este código de retiro ya fue registrado.')
        if modo_widget:
            horario = recepcion_codigos_abierta()
            bancos_activos = sistema_config.get('bancos_activos', {'pichincha': True, 'guayaquil': True, 'produbanco': True})
            token = req.form.get('token', '').strip()
            usuario_widget = req.form.get('usuario', 'Widget-Externo')
            cliente_externo = req.form.get('cliente_externo', 'Desconocido')
            referencia_externa = (req.form.get('referencia_externa') or req.args.get('referencia_externa') or '').strip()
            return render_template('widget_retiro.html', usuario=usuario_widget, token=token, horario_activo=horario, bancos_activos=bancos_activos, cliente_externo=cliente_externo, referencia_externa=referencia_externa, modo_prueba=modo_prueba, form_action=form_action, error='Este código de retiro ya fue ingresado al sistema.'), 409
        flash('⚠️ ADVERTENCIA: Este código de retiro ya fue ingresado al sistema. No se puede duplicar.', 'error')
        return redirect(req.url)

    if error or not transaccion_id:
        return rechazar(error or 'No se pudo guardar el retiro. Vuelve a intentarlo.', 503)

    if modo_widget:
        return render_widget_postmessage_exito(
            monto_total_str,
            str_imagenes,
            transaccion_id=transaccion_id,
            referencia_externa=referencia_externa,
        )

    usuarios_para_recibo = ""
    if is_split:
        recibo_desglose = []
        for u in usuarios:
            monto_u = req.form.get(f'monto_usuario_{u}', '0.00')
            recibo_desglose.append(f"{u} (${monto_u})")
        usuarios_para_recibo = "<br>".join(recibo_desglose)
    else:
        usuarios_para_recibo = usuarios[0]

    session['recibo_retiro'] = {
        'transaccion_id': transaccion_id,
        'banco': banco.upper() if banco else 'NO ESPECIFICADO',
        'monto': monto_total_str,
        'usuario': usuarios_para_recibo,
        'fecha': hora_ecuador().strftime("%d/%m/%Y %I:%M %p")
    }

    flash(f'✅ ¡Datos enviados correctamente!', 'success')
    return redirect(req.url)

@app.route('/login', methods=['GET', 'POST'])
def login():
    return vista_login(url_prefix='')

def vista_login(url_prefix=''):
    if url_prefix:
        asegurar_datos_simulador()

    entorno_solicitado = 'pruebas' if url_prefix else 'produccion'
    if 'usuario' in session and session.get('entorno') == entorno_solicitado and request.method == 'GET':
        if url_prefix:
            return redirect(ruta_por_rol_simulador(session['rol'], session['usuario']))
        return redirect(ruta_por_rol(session['rol'], session['usuario']))

    if request.method == 'POST':
        username = request.form.get('username').lower()
        password = request.form.get('password')
        users = db_usuarios()
        if username in users and users[username]['password'] == password:
            session.permanent = True
            session['usuario'] = username
            session['rol'] = users[username]['rol']
            session['permisos'] = users[username].get('permisos', [])
            session['entorno'] = entorno_solicitado
            ip_cliente = limpiar_ip(request)
            if ip_cliente in bloqueos_ip:
                del bloqueos_ip[ip_cliente]
            guardar_log_seguridad('INFO', 'Inicio de Sesión', f'🔐 El usuario {username.capitalize()} inició sesión exitosamente.', request, f"Rol: {session['rol']}")
            if url_prefix:
                return redirect(ruta_por_rol_simulador(session['rol'], username))
            return redirect(ruta_por_rol(session['rol'], username))

        ip_cliente = limpiar_ip(request)
        if ip_cliente not in bloqueos_ip:
            bloqueos_ip[ip_cliente] = {'fallos': 0, 'bloqueado_hasta': None}
        bloqueos_ip[ip_cliente]['fallos'] += 1

        login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
        if bloqueos_ip[ip_cliente]['fallos'] >= 5:
            bloqueos_ip[ip_cliente]['bloqueado_hasta'] = time.time() + (24 * 3600)
            guardar_log_seguridad('GRAVE', 'Bloqueo WAF', f'🛑 IP {ip_cliente} BLOQUEADA por 24h (Múltiples fallos de login).', request)
            flash('Demasiados intentos. Tu IP ha sido bloqueada.', 'error')
            return redirect(login_route)

        guardar_log_seguridad('MEDIO', 'Fallo de Login', f'⚠️ Intento fallido de login ({bloqueos_ip[ip_cliente]["fallos"]}/5) para: {username}', request)
        flash('Usuario o contraseña incorrectos', 'error')

    form_action = f'{url_prefix}/login' if url_prefix else url_for('login')
    return render_template('login.html', form_action=form_action, entorno_staging=bool(url_prefix))

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/actualizar_ubicacion', methods=['POST'])
def actualizar_ubicacion():
    data = request.json
    usuario = data.get('usuario')
    if usuario:
        ubicaciones_cobradores[usuario] = {
            'lat': data.get('lat'),
            'lng': data.get('lng'),
            'ultima_vez': hora_ecuador().strftime('%H:%M:%S')
        }
    return jsonify({"status": "ok"})

@app.route('/obtener_ubicaciones')
def obtener_ubicaciones():
    if session.get('rol') not in ['supremo', 'recaudador']:
        return jsonify({}), 403
    return jsonify(ubicaciones_cobradores)
# --- MODIFICAR LA RUTA /admin EN APP.PY ---
# (Solo te muestro la parte que cambia dentro de la función admin())
@app.route('/admin')
def admin():
    return vista_admin(url_prefix='')

def vista_admin(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    if session.get('rol') not in ['supremo', 'recaudador'] and 'ver_retiros' not in mis_permisos:
        return redirect(login_route)
    
    regs = db_registros()
    activos_todos = [r for r in regs if r['estado'] == 'activo']
    activos = [r for r in activos_todos if not r.get('asignado_a')]
    claves_deuda_firme = obtener_claves_clientes_con_deuda_firme(regs)
    users = db_usuarios()
    
    cobradores_raw = [u for u, info in users.items() if info['rol'] == 'cobrador' or 'procesar_retiros' in info.get('permisos', [])]
    
    cobradores = []
    for c in cobradores_raw:
        esta_disponible = users[c].get('disponible', True)
        cobradores.append({
            'username': c,
            'nombre_mostrar': users[c].get('nombre', c).capitalize(),
            'disponible': esta_disponible,
            'auto_asignable': bool(users[c].get('auto_asignable', False)),
        })
    
    hoy_ecuador = hora_ecuador().strftime("%d/%m/%Y")
    stats_cobradores = {}
    
    for c_dict in cobradores:
        c_nombre = c_dict['username']
        stats_cobradores[c_nombre] = {
            'total_dia': 0.0, 
            'total_acumulado': 0.0, 
            'desglose_fechas': {}, 
            'fallidos': [], 
            'asignados': [],
            'asignados_count': 0, 
            'asignados_valor': 0.0
        }
        
    for r in regs:
        asignado = r.get('asignado_a')
        if asignado in stats_cobradores:
            if url_prefix or not r.get('es_prueba', False):
                if r['estado'] == 'activo':
                    stats_cobradores[asignado]['asignados'].append(dict(
                        r, vence_en=vencimiento_codigo_asignado(r)))
                    stats_cobradores[asignado]['asignados_count'] += 1
                    try: stats_cobradores[asignado]['asignados_valor'] += float(r['monto'])
                    except: pass
                    
                if not r.get('liquidado', False):
                    if r['estado'] == 'retirado':
                        try:
                            monto = float(r['monto'])
                            stats_cobradores[asignado]['total_acumulado'] += monto
                            
                            fecha_corta = r['fecha'].split(' ')[0]
                            if fecha_corta not in stats_cobradores[asignado]['desglose_fechas']:
                                stats_cobradores[asignado]['desglose_fechas'][fecha_corta] = 0.0
                            stats_cobradores[asignado]['desglose_fechas'][fecha_corta] += monto
                            
                            if r['fecha'].startswith(hoy_ecuador):
                                stats_cobradores[asignado]['total_dia'] += monto
                        except: pass
                        
                # Auditar la caja no salda la deuda del cliente. Los caídos y
                # vencidos siguen visibles hasta que cambien de estado.
                if r['estado'] in ESTADOS_CAIDOS_TARJETA:
                    stats_cobradores[asignado]['fallidos'].append(r)

    for stats in stats_cobradores.values():
        stats['asignados'].sort(key=lambda r: r['vence_en'] if r['vence_en'] is not None else float('inf'))

    cantidad_caidos = 0
    cantidad_expirados = 0
    rol_sesion = session.get('rol')
    if rol_sesion in ['supremo', 'reportes']:
        cantidad_caidos, cantidad_expirados = contar_pendientes_gestion(regs, url_prefix)

    return render_template('admin.html', 
                           activos=activos,
                           activos_todos=activos_todos,
                           cobradores=cobradores, # Ahora es una lista de diccionarios
                           stats_cobradores=stats_cobradores, 
                           ahora_servidor=time.time(),
                           mi_usuario=session['usuario'], 
                           rol=rol_sesion,
                           auto_asignar=sistema_config['auto_asignar'],
                           usuarios_db=users,
                           claves_deuda_firme=claves_deuda_firme,
                           url_prefix=url_prefix,
                           entorno_staging=bool(url_prefix),
                           cantidad_caidos=cantidad_caidos,
                           cantidad_expirados=cantidad_expirados)

@app.route('/toggle_auto', methods=['POST'])
def toggle_auto():
    if session.get('rol') not in ['supremo', 'recaudador']: return redirect(url_for('login'))
    sistema_config['auto_asignar'] = not sistema_config['auto_asignar']
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    if sistema_config['auto_asignar']:
        # NUEVA LÓGICA: INCLUYE A LOS QUE TIENEN PERMISO DE PROCESAR
        cobradores = [u for u, info in usuarios_db.items() if info['rol'] == 'cobrador' or 'procesar_retiros' in info.get('permisos', [])]
        if cobradores:
            for r in registros:
                if r['estado'] == 'activo' and r['asignado_a'] is None:
                    cargas = {c: 0 for c in cobradores}
                    for calc in registros:
                        if calc['estado'] == 'activo' and calc['asignado_a'] in cargas:
                            cargas[calc['asignado_a']] += 1
                    mejor = min(cargas, key=cargas.get)
                    r['asignado_a'] = mejor
                    r['asignacion_estado'] = 'asignado'
                    r['historial'].append(f"[{hora_actual}] 👤 Asignado a {mejor.capitalize()} (Robot)")
        flash('🤖 Robot de Auto-Asignación ENCENDIDO.', 'success')
    else:
        flash('⏸️ Robot APAGADO. Modo manual activado.', 'error')
        
    guardar_datos()
    return redirect(url_for('admin'))

@app.route('/asignar', methods=['POST'])
def asignar_trabajo():
    return ejecutar_asignar(url_prefix='')

def _respuesta_asignar(ok, mensaje, url_prefix='', codigo=200):
    """Respuesta compatible con fetch (JSON) y con formularios clásicos (redirect)."""
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in (request.headers.get('Accept') or ''):
        return jsonify({'success': ok, 'mensaje': mensaje}), codigo
    if ok:
        flash(mensaje, 'success' if ok else 'error')
    else:
        flash(mensaje, 'error')
    url_retorno = request.referrer or (f'{url_prefix}/admin' if url_prefix else url_for('admin'))
    return redirect(url_retorno)

def _id_registro_coincide(registro, registro_id):
    try:
        return int(registro.get('id', 0)) == int(registro_id)
    except (TypeError, ValueError):
        return False

def ejecutar_asignar(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')

    if session.get('rol') not in ['supremo', 'recaudador'] and 'ver_retiros' not in mis_permisos and 'procesar_retiros' not in mis_permisos:
        return redirect(login_route)

    try:
        registro_id = int(request.form.get('id', 0))
    except (TypeError, ValueError):
        return _respuesta_asignar(False, 'ID de registro inválido', url_prefix, 400)

    trabajador = (request.form.get('trabajador') or '').strip()
    if not trabajador:
        return _respuesta_asignar(False, 'Debe indicar un cobrador', url_prefix, 400)

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    regs = registros_pruebas if url_prefix else registros

    registro_afectado = None
    for r in regs:
        if not _id_registro_coincide(r, registro_id):
            continue

        registro_afectado = r
        viejo_asignado = r.get('asignado_a')

        if trabajador == '__SIN_ASIGNAR__':
            r['asignado_a'] = None
            r['asignacion_estado'] = 'no_asignado'
            r['visto_por_cobrador'] = False
            r['historial'].append(f"[{hora_actual}] 🔄 Movido a 'Sin Asignar' por {session['usuario'].capitalize()}")
            break

        if viejo_asignado == trabajador:
            return _respuesta_asignar(True, f'El código ya estaba asignado a {trabajador.capitalize()}.', url_prefix)

        if viejo_asignado and viejo_asignado != trabajador:
            r['asignado_a'] = trabajador
            r['asignacion_estado'] = 'reasignado'
            r['historial'].append(f"[{hora_actual}] 🔄 Reasignado a {trabajador.capitalize()} por {session['usuario'].capitalize()}")
        else:
            r['asignado_a'] = trabajador
            r['asignacion_estado'] = 'asignado'
            r['historial'].append(f"[{hora_actual}] 👤 Asignado a {trabajador.capitalize()} por {session['usuario'].capitalize()}")

        if not es_entorno_staging() and not url_prefix:
            monto_retiro = r.get('monto', '')
            banco_retiro = str(r.get('banco') or '').upper()
            cliente_retiro = r.get('usuario', '')
            ahora = hora_ecuador()
            users_db = db_usuarios()
            nombre_trabajador_asignado = (users_db.get(trabajador) or {}).get('nombre') or trabajador

            # Paso 1: Ticket exclusivo para el trabajador asignado
            mensaje_ticket = (
                f"🏃 <b>¡NUEVO RETIRO ASIGNADO!</b> 🏃\n\n"
                f"💰 <b>Monto:</b> ${_escapar_html_telegram(monto_retiro)}\n"
                f"🏦 <b>Banco:</b> {_escapar_html_telegram(banco_retiro)}\n"
                f"📅 <b>Fecha:</b> {ahora.strftime('%d/%m/%Y')}\n"
                f"⏰ <b>Hora:</b> {ahora.strftime('%I:%M %p')}\n\n"
                f"⏳ <i>¡Abre tu bandeja rápido antes de que expire!</i>"
            )
            disparar_alerta_telegram(trabajador, mensaje_ticket)

            # --- INICIO DE NOTIFICACIÓN A JEFES ---
            try:
                jefes = obtener_jefes_con_telegram()
                mensaje_jefes = (
                    f"✅ <b>ASIGNACIÓN CONFIRMADA</b> ✅\n\n"
                    f"💰 <b>Monto:</b> ${_escapar_html_telegram(monto_retiro)}\n"
                    f"🏦 <b>Banco:</b> {_escapar_html_telegram(banco_retiro)}\n"
                    f"👤 <b>Cliente:</b> {_escapar_html_telegram(cliente_retiro)}\n"
                    f"➡️ <b>Asignado a:</b> {_escapar_html_telegram(str(nombre_trabajador_asignado).capitalize())}"
                )
                print(f"📢 Enviando ASIGNACIÓN CONFIRMADA a {len(jefes)} jefe(s)...")
                for jefe in jefes:
                    if jefe.get('username') == trabajador:
                        continue
                    disparar_telegram_chat_id(
                        jefe['telegram_id'],
                        mensaje_jefes,
                        etiqueta=jefe.get('username', 'jefe'),
                    )
            except Exception as e:
                print(f"Error al enviar confirmación a jefes: {e}")
                traceback.print_exc()
            # --- FIN DE NOTIFICACIÓN A JEFES ---
        break

    if not registro_afectado:
        return _respuesta_asignar(False, f'No se encontró el registro #{registro_id}', url_prefix, 404)

    guardar_datos()

    if trabajador == '__SIN_ASIGNAR__':
        return _respuesta_asignar(True, 'El código ha sido desasignado exitosamente.', url_prefix)

    return _respuesta_asignar(True, f'Asignado a {trabajador.capitalize()} correctamente.', url_prefix)
# ==========================================
# RUTAS DE PAPELERA DE RECICLAJE
# ==========================================
@app.route('/mover_papelera', methods=['POST'])
def mover_papelera():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos:
        return redirect(url_for('login'))

    registro_id = int(request.form.get('id'))
    motivo = request.form.get('motivo_borrado', 'Sin motivo')
    prefix = request.form.get('url_prefix', '')
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')

    regs = db_registros()
    for r in regs:
        if r['id'] == registro_id:
            r['estado_previo'] = r['estado']
            r['estado'] = 'papelera'
            r['historial'].append(f"[{hora_actual}] 🗑️ Movido a papelera por {session['usuario'].capitalize()}. Motivo: {motivo}")
            break

    guardar_datos()
    flash('Registro movido a la papelera.', 'success')

    # Retornar al administrador o a reportes manteniendo el entorno
    if 'reportes' in request.referrer:
        return redirect(request.referrer)
    return redirect(f"{prefix}/admin")

@app.route('/restaurar_papelera', methods=['POST'])
def restaurar_papelera():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos: return redirect(url_for('login'))
    
    registro_id = int(request.form.get('id'))
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    
    for r in registros:
        if r['id'] == registro_id and r['estado'] == 'papelera':
            r['estado'] = r.get('estado_previo', 'activo')
            r['historial'].append(f"[{hora_actual}] ♻️ Restaurado de papelera por {session['usuario'].capitalize()}.")
            break
            
    guardar_datos()
    flash('Registro restaurado exitosamente.', 'success')
    return redirect(url_for('vista_papelera'))

@app.route('/papelera')
def vista_papelera():
    return render_vista_papelera(url_prefix='')

def render_vista_papelera(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in session.get('permisos', []):
        return redirect(login_route)
    eliminados = [r for r in db_registros() if r['estado'] == 'papelera']
    return render_template('papelera.html', eliminados=eliminados, mi_usuario=session['usuario'], rol=session.get('rol'), url_prefix=url_prefix)

@app.route('/marcar_retirado', methods=['POST'])
def marcar_retirado():
    return ejecutar_marcar_retirado()

def ejecutar_marcar_retirado(registro_id=None, banco_real=None):
    bloqueo = asegurar_sesion_simulador() if es_entorno_staging() else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    mis_permisos = session.get('permisos', [])
    login_route = login_url_simulador() if es_entorno_staging() else url_for('login')
    if session.get('rol') not in ['supremo', 'cobrador'] and 'procesar_retiros' not in mis_permisos:
        return redirect(login_route)

    if registro_id is None:
        registro_id = int(request.form.get('id'))
    if banco_real is None:
        banco_real = request.form.get('banco_real', 'No especificado').strip()

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    registro_afectado = None
    regs = db_registros()

    for r in regs:
        if r['id'] == registro_id:
            r['estado'] = 'retirado'
            r['banco_real_retiro'] = banco_real.upper()
            r['minutos_demora'] = _calcular_minutos_demora_registro(r)

            r['historial'].append(f"[{hora_actual}] ✅ Retirado en {banco_real.upper()} por {session['usuario'].capitalize()}")
            ocultar_deudas_previas_tras_retiro_exitoso(regs, r, hora_actual)
            registro_afectado = r
            break

    guardar_datos()

    if registro_afectado:
        referencia_externa = registro_afectado.get('referencia_externa')
        if registro_afectado.get('origen_socio') == 'fercho':
            disparar_webhook_fercho(registro_afectado, 'RETIRADO', request.host_url)
        else:
            notificar_webhook_socio_desde_registro(registro_afectado, 'completado', referencia_externa=referencia_externa)

    flash('¡Retiro marcado como completado!', 'success')
    return redirect(request.referrer)

@app.route('/marcar_fallido', methods=['POST'])
def marcar_fallido():
    return ejecutar_marcar_fallido()

def ejecutar_marcar_fallido(registro_id=None, motivo=None):
    bloqueo = asegurar_sesion_simulador() if es_entorno_staging() else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    mis_permisos = session.get('permisos', [])
    login_route = login_url_simulador() if es_entorno_staging() else url_for('login')
    if session.get('rol') not in ['supremo', 'cobrador'] and 'procesar_retiros' not in mis_permisos:
        return redirect(login_route)

    if registro_id is None:
        registro_id = int(request.form.get('id'))
    if motivo is None:
        motivo = request.form.get('motivo', 'Sin especificar')

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')

    imagenes = request.files.getlist('evidencia_fallo')
    nombres_imagenes = []
    for img in imagenes:
        if img and img.filename != '':
            nombre = secure_filename(f"evidencia_fallo_{hora_ecuador().strftime('%Y%m%d%H%M%S')}_{img.filename}")
            ruta_destino = os.path.join(app.config['UPLOAD_FOLDER'], nombre)
            try:
                img.stream.seek(0)
                sellar_imagen_evidencia(ruta_destino, img.stream, hora_actual)
            except Exception as e:
                print(f"Error al sellar evidencia {nombre}: {e}")
                img.stream.seek(0)
                img.save(ruta_destino)
            nombres_imagenes.append(nombre)
    str_imagenes_fallo = ",".join(nombres_imagenes) if nombres_imagenes else None

    usuario_afectado = None
    registro_afectado = None
    regs = db_registros()

    for r in regs:
        if r['id'] == registro_id:
            usuario_afectado = r['usuario']

            if str_imagenes_fallo:
                r['imagen_fallo'] = str_imagenes_fallo

            tiene_deuda_previa = any(
                reg for reg in regs
                if reg['usuario'] == usuario_afectado
                and reg['id'] != registro_id
                and reg['estado'] in list(ESTADOS_CAIDOS_TARJETA) + [ESTADO_PENDIENTE_CRUCE]
            )

            if tiene_deuda_previa:
                r['estado'] = 'fallido_revision'
                r['motivo_fallo'] = motivo
                r['historial'].append(f"[{hora_actual}] ⚠️ Marcado como NO SALIÓ por {session['usuario'].capitalize()}. Motivo: {motivo}")
                flash(f'El retiro de {usuario_afectado} se envió a REVISIÓN porque el cliente ya tiene deudas previas.', 'error')
                guardar_log_seguridad('MEDIO', 'Bloqueo por Deuda', f'🛑 Retiro de {usuario_afectado} enviado a REVISIÓN porque el cliente ya tiene deudas previas.', request)
            else:
                r['estado'] = 'fallido'
                r['motivo_fallo'] = motivo
                r['historial'].append(f"[{hora_actual}] ❌ Marcado como NO SALIÓ (Deuda) por {session['usuario'].capitalize()}. Motivo: {motivo}")
                flash(f'⚠️ Retiro de {usuario_afectado} marcado como FALLIDO (Deuda).', 'error')
            registro_afectado = r
            break

    guardar_datos()

    if registro_afectado:
        referencia_externa = registro_afectado.get('referencia_externa')
        if registro_afectado.get('origen_socio') == 'fercho':
            estado_fercho = 'FALLIDO_REVISION' if registro_afectado.get('estado') == 'fallido_revision' else 'FALLIDO'
            disparar_webhook_fercho(registro_afectado, estado_fercho, request.host_url)
        else:
            notificar_webhook_socio_desde_registro(registro_afectado, 'fallido', referencia_externa=referencia_externa)

        # Auditoría Telegram: solo Supremo / Recaudador
        if not es_entorno_staging():
            ahora = hora_ecuador()
            dias_semana = {
                0: 'Lunes', 1: 'Martes', 2: 'Miércoles', 3: 'Jueves',
                4: 'Viernes', 5: 'Sábado', 6: 'Domingo',
            }
            dia_nombre = dias_semana.get(ahora.weekday(), '')
            cobrador_sesion = session.get('usuario', 'Desconocido')
            users_db = db_usuarios()
            nombre_cobrador = (users_db.get(cobrador_sesion) or {}).get('nombre') or cobrador_sesion

            mensaje_tg = (
                f"❌ <b>¡ALERTA: CÓDIGO NO RETIRADO!</b> ❌\n\n"
                f"💰 <b>Monto:</b> ${registro_afectado.get('monto', '')}\n"
                f"🏦 <b>Banco:</b> {str(registro_afectado.get('banco') or '').upper()}\n"
                f"👤 <b>Cliente:</b> {registro_afectado.get('usuario', '')}\n"
                f"🛑 <b>Reportado por (Cobrador):</b> {str(nombre_cobrador).capitalize()}\n"
                f"📅 <b>Día y Fecha:</b> {dia_nombre}, {ahora.strftime('%d/%m/%Y')}\n"
                f"⏰ <b>Hora:</b> {ahora.strftime('%I:%M %p')}"
            )
            admins_auditoria = [
                u for u, info in users_db.items()
                if info.get('rol') in ['supremo', 'recaudador'] and str(info.get('telegram_id') or '').strip()
            ]
            for admin in admins_auditoria:
                disparar_alerta_telegram(admin, mensaje_tg)

    return redirect(request.referrer)

@app.route('/gestionar_deuda', methods=['POST'])
def gestionar_deuda():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos: return redirect(url_for('login'))
    
    id_revision = int(request.form.get('id_revision'))
    accion = request.form.get('accion') 
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')

    registro_revision = next((r for r in registros if r['id'] == id_revision), None)

    if registro_revision and registro_revision['estado'] == 'fallido_revision':
        if accion == 'fusionar':
            registro_revision['estado'] = 'fusionado'
            registro_revision['historial'].append(f"[{hora_actual}] 🔗 Confirmado como REPOSICIÓN (No suma).")
            flash(f'Deuda fusionada. No se duplicó el valor.', 'success')
        elif accion == 'sumar':
            registro_revision['estado'] = 'fallido'
            registro_revision['historial'].append(f"[{hora_actual}] ➕ Confirmada como NUEVA DEUDA independiente.")
            flash(f'Nueva deuda sumada al historial del cliente.', 'error')

    guardar_datos()
    return redirect(url_for('vista_reportes', vista='historial'))

@app.route('/pago_alternativo', methods=['POST'])
def pago_alternativo():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos: return redirect(url_for('login'))
    
    id_deuda = int(request.form.get('id_deuda'))
    metodo = request.form.get('metodo_pago')
    descripcion = request.form.get('descripcion')
    
    try:
        valor_pagado = float(request.form.get('valor_pagado'))
    except:
        flash("Valor de pago inválido.", "error")
        return redirect(url_for('vista_reportes', vista='historial'))

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    
    def format_num(val):
        return int(val) if float(val).is_integer() else round(float(val), 2)

    deuda_record = next((r for r in registros if r['id'] == id_deuda), None)
    
    if deuda_record and es_deuda_cruzable(deuda_record['estado']):
        monto_actual = float(deuda_record['monto'])
        
        imagenes = request.files.getlist('comprobante_pago')
        nombres_imagenes = []
        for img in imagenes:
            if img and img.filename != '':
                nombre = secure_filename(f"pago_alterno_{hora_ecuador().strftime('%Y%m%d%H%M%S')}_{img.filename}")
                img.save(os.path.join(app.config['UPLOAD_FOLDER'], nombre))
                nombres_imagenes.append(nombre)
        str_imagenes = ",".join(nombres_imagenes) if nombres_imagenes else None

        nuevo_ingreso = {
            'id': int(time.time() * 1000) + random.randint(1, 999),
            'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"),
            'banco': metodo, 
            'celular': 'Pago Manual',
            'cedula': deuda_record.get('cedula', ''), 
            'monto': str(format_num(valor_pagado)),
            'usuario': deuda_record['usuario'],
            'hora_limite': '',
            'detalles': {'codigo_pichincha': '', 'guayaquil_retiro': '', 'guayaquil_envio': '', 'seguridad': ''},
            'imagen': str_imagenes,
            'asignado_a': session.get('usuario'), 
            'estado': 'retirado',
            'historial': [f"[{hora_actual}] 💰 Creado por {session.get('usuario').capitalize()} vía {metodo}. Ref: {descripcion}"],
            'liquidado': False,
            'saldo_disponible': 0
        }
        registros.insert(0, nuevo_ingreso)

        if valor_pagado >= monto_actual:
            deuda_record['estado'] = 'saldado'
            deuda_record['historial'].append(f"[{hora_actual}] ✅ Pagado totalmente vía {metodo} (${format_num(valor_pagado)}). Ref: {descripcion}")
            flash(f'✅ Deuda saldada completamente con {metodo} y registrada en Completados.', 'success')
        else:
            restante = monto_actual - valor_pagado
            deuda_record['monto'] = str(format_num(restante))
            deuda_record['historial'].append(f"[{hora_actual}] ⚠️ Abono parcial de ${format_num(valor_pagado)} vía {metodo}. Ref: {descripcion}")
            flash(f'⚠️ Abono de {metodo} guardado en Completados. Aún se deben ${format_num(restante)}.', 'success')

    guardar_datos()
    return redirect(url_for('vista_reportes', vista='historial'))

@app.route('/saldar_deuda', methods=['POST'])
def saldar_deuda():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos: return redirect(url_for('login'))
    
    id_deuda_raw = request.form.get('id_deuda')
    id_pago = int(request.form.get('id_pago'))

    pago_record = next((r for r in registros if r['id'] == id_pago), None)
    if not pago_record:
        flash("Pago no encontrado.", "error")
        return redirect(url_for('vista_reportes', vista='historial'))

    try:
        monto_pago_disp = float(pago_record.get('saldo_disponible', pago_record['monto']))
    except ValueError:
        flash("Error calculando el saldo del pago.", "error")
        return redirect(url_for('vista_reportes', vista='historial'))

    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')

    def format_num(val):
        return int(val) if float(val).is_integer() else round(float(val), 2)

    if str(id_deuda_raw).startswith('total_'):
        usuario_deudor = str(id_deuda_raw).split('total_')[1]
        
        # CANDADO 1: Solo tomamos deudas donde el id_pago sea MAYOR (posterior) al id de la deuda
        deudas_usuario = [r for r in registros if r['usuario'] == usuario_deudor and es_deuda_cruzable(r['estado']) and r['id'] < id_pago]
        
        if not deudas_usuario:
            flash("No hay deudas válidas anteriores a este pago para cruzar.", "error")
            return redirect(url_for('vista_reportes', vista='historial'))
        
        monto_inicial_pago = monto_pago_disp
        for deuda in deudas_usuario:
            if monto_pago_disp <= 0:
                break
            monto_deuda_actual = float(deuda['monto'])
            
            if monto_pago_disp >= monto_deuda_actual:
                monto_pago_disp -= monto_deuda_actual
                deuda['estado'] = 'saldado'
                deuda['historial'].append(f"[{hora_actual}] ✅ Deuda saldada (Abono a Total) usando el pago posterior #{id_pago}.")
            else:
                restante = monto_deuda_actual - monto_pago_disp
                deuda['monto'] = str(format_num(restante))
                deuda['historial'].append(f"[{hora_actual}] ⚠️ Abono parcial de ${format_num(monto_pago_disp)} (Abono a Total) con pago posterior #{id_pago}.")
                monto_pago_disp = 0
                break
        
        pago_record['saldo_disponible'] = monto_pago_disp
        total_descontado = monto_inicial_pago - monto_pago_disp
        pago_record['historial'].append(f"[{hora_actual}] 🔄 Se destinaron ${format_num(total_descontado)} para abonar a la deuda TOTAL del cliente.")
        flash(f'✅ Abono masivo procesado exitosamente. Se descontaron ${format_num(total_descontado)}.', 'success')

    else:
        id_deuda = int(id_deuda_raw)
        deuda_record = next((r for r in registros if r['id'] == id_deuda), None)

        if deuda_record:
            # CANDADO 2: Verificamos directamente que el pago sea posterior a esta deuda puntual
            if id_pago < id_deuda:
                flash("Error: El pago debe haber ingresado DESPUÉS de la deuda para poder cruzarlo.", "error")
                return redirect(url_for('vista_reportes', vista='historial'))

            monto_deuda = float(deuda_record['monto'])
            if monto_pago_disp >= monto_deuda:
                sobrante = monto_pago_disp - monto_deuda
                deuda_record['estado'] = 'saldado'
                deuda_record['historial'].append(f"[{hora_actual}] ✅ Deuda cubierta usando el pago exitoso #{id_pago}.")
                pago_record['saldo_disponible'] = sobrante
                pago_record['historial'].append(f"[{hora_actual}] 🔄 Se destinaron ${format_num(monto_deuda)} para saldar la deuda #{id_deuda}.")
                flash(f'✅ Deuda saldada. El pago se mantiene intacto en Completados.', 'success')
            else:
                restante_deuda = monto_deuda - monto_pago_disp
                deuda_record['monto'] = str(format_num(restante_deuda))
                deuda_record['historial'].append(f"[{hora_actual}] ⚠️ Abono de ${format_num(monto_pago_disp)} usando el pago #{id_pago}.")
                pago_record['saldo_disponible'] = 0
                pago_record['historial'].append(f"[{hora_actual}] 🔄 Todo el dinero de este pago se usó para abonar a la deuda #{id_deuda}.")
                flash(f'⚠️ Abono cruzado. El cliente aún debe ${format_num(restante_deuda)}.', 'success')

    guardar_datos()
    return redirect(url_for('vista_reportes', vista='historial'))

@app.route('/eliminar_registro', methods=['POST'])
def eliminar_registro():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos:
        return redirect(url_for('login'))

    registro_id = int(request.form.get('id'))
    vista_origen = request.form.get('vista_origen', 'historial')
    prefix = request.form.get('url_prefix', '')

    regs = db_registros()
    registro_a_borrar = next((r for r in regs if r['id'] == registro_id), None)

    if registro_a_borrar:
        if registro_a_borrar.get('imagen'):
            imagenes = registro_a_borrar['imagen'].split(',')
            for img in imagenes:
                ruta_imagen = os.path.join(app.config['UPLOAD_FOLDER'], img)
                if os.path.exists(ruta_imagen):
                    try: os.remove(ruta_imagen)
                    except: pass
        regs.remove(registro_a_borrar)
        guardar_datos()
        flash('🗑️ Registro eliminado permanentemente.', 'success')
    else:
        flash('Error: registro no encontrado.', 'error')

    if vista_origen == 'papelera':
        return redirect(f"{prefix}/papelera")
    return redirect(f"{prefix}/reportes?vista={vista_origen}")

@app.route('/usuarios')
def lista_usuarios():
    return vista_lista_usuarios(url_prefix='')

def vista_lista_usuarios(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo
    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    if session.get('rol') != 'supremo' and 'gestionar_usuarios' not in mis_permisos:
        return redirect(login_route)
    users = {**usuarios_pruebas, **cobradores_pruebas} if url_prefix else usuarios_db
    return render_template('usuarios.html', usuarios=users, mi_usuario=session['usuario'], rol=session.get('rol'), url_prefix=url_prefix, entorno_staging=bool(url_prefix))

@app.route('/usuarios/crear', methods=['GET', 'POST'])
def crear_usuario():
    return vista_crear_usuario(url_prefix='')

def vista_crear_usuario(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo
    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    lista_route = f'{url_prefix}/usuarios' if url_prefix else url_for('lista_usuarios')
    if session.get('rol') != 'supremo' and 'gestionar_usuarios' not in mis_permisos:
        return redirect(login_route)
    if request.method == 'POST':
        username = request.form.get('username').lower()
        permisos_marcados = request.form.getlist('permisos')
        nuevo_usuario = {
            'nombre': request.form.get('nombre', username),
            'apellido': '',
            'email': '',
            'password': request.form.get('password'),
            'rol': request.form.get('rol'),
            'permisos': permisos_marcados,
            'estado': 'Activo',
            'telegram_id': request.form.get('telegram_id', '').strip(),
        }
        if url_prefix:
            if usuario_existe_en_staging(username):
                flash('El nombre de usuario ya existe en el simulador.', 'error')
                return redirect(f'{url_prefix}/usuarios/crear')
            if _es_cobrador_simulador(nuevo_usuario):
                nuevo_usuario['disponible'] = True
            guardar_usuario_en_staging(username, nuevo_usuario)
        else:
            if username in usuarios_db:
                flash('El nombre de usuario ya existe.', 'error')
                return redirect(url_for('crear_usuario'))
            usuarios_db[username] = nuevo_usuario
            if not guardar_datos():
                usuarios_db.pop(username, None)
                flash('No se pudo guardar el usuario ni sus permisos. Intenta nuevamente.', 'error')
                return redirect(url_for('crear_usuario'))
        flash(f'Usuario {username} creado con éxito como {request.form.get("rol")}.', 'success')
        return redirect(lista_route)
    return render_template('crear_usuario.html', mi_usuario=session['usuario'], rol=session.get('rol'), url_prefix=url_prefix, entorno_staging=bool(url_prefix))

@app.route('/editar_usuario', methods=['POST'])
def editar_usuario():
    return ejecutar_editar_usuario(url_prefix='')

def ejecutar_editar_usuario(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo
    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    lista_route = f'{url_prefix}/usuarios' if url_prefix else url_for('lista_usuarios')
    if session.get('rol') != 'supremo' and 'gestionar_usuarios' not in mis_permisos:
        return redirect(login_route)

    username = request.form.get('username', '').lower()
    permisos_marcados = request.form.getlist('permisos')

    if url_prefix:
        existente = obtener_usuario_staging(username)
        if not existente:
            flash('Error: Usuario no encontrado en el simulador.', 'error')
            return redirect(lista_route)
        actualizado = copy.deepcopy(existente)
        actualizado['nombre'] = request.form.get('nombre', actualizado.get('nombre'))
        actualizado['email'] = request.form.get('email', actualizado.get('email', ''))
        actualizado['rol'] = request.form.get('rol', actualizado.get('rol'))
        actualizado['estado'] = request.form.get('estado', actualizado.get('estado'))
        actualizado['permisos'] = permisos_marcados
        actualizado['telegram_id'] = request.form.get('telegram_id', '').strip()
        nueva_pass = request.form.get('password')
        if nueva_pass and nueva_pass.strip():
            actualizado['password'] = nueva_pass
        if _es_cobrador_simulador(actualizado):
            actualizado.setdefault('disponible', True)
        guardar_usuario_en_staging(username, actualizado)
    else:
        if username in usuarios_db:
            anterior = copy.deepcopy(usuarios_db[username])
            usuarios_db[username]['nombre'] = request.form.get('nombre', usuarios_db[username]['nombre'])
            usuarios_db[username]['email'] = request.form.get('email', usuarios_db[username]['email'])
            usuarios_db[username]['rol'] = request.form.get('rol', usuarios_db[username]['rol'])
            usuarios_db[username]['estado'] = request.form.get('estado', usuarios_db[username]['estado'])
            usuarios_db[username]['permisos'] = permisos_marcados
            usuarios_db[username]['telegram_id'] = request.form.get('telegram_id', '').strip()
            nueva_pass = request.form.get('password')
            if nueva_pass and nueva_pass.strip() != '':
                usuarios_db[username]['password'] = nueva_pass
            if not guardar_datos():
                usuarios_db[username] = anterior
                flash('No se pudieron guardar los cambios ni los permisos. Intenta nuevamente.', 'error')
                return redirect(lista_route)
        else:
            flash('Error: Usuario no encontrado en la base de datos.', 'error')
            return redirect(lista_route)

    flash(f'✅ Usuario "{username}" actualizado correctamente.', 'success')
    return redirect(lista_route)

@app.route('/eliminar_usuario', methods=['POST'])
def eliminar_usuario():
    return ejecutar_eliminar_usuario(url_prefix='')

def ejecutar_eliminar_usuario(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo
    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    lista_route = f'{url_prefix}/usuarios' if url_prefix else url_for('lista_usuarios')
    if session.get('rol') != 'supremo' and 'gestionar_usuarios' not in mis_permisos:
        return redirect(login_route)

    username = request.form.get('username', '').lower()

    if username == session.get('usuario'):
        flash('No puedes eliminar tu propia cuenta activa.', 'error')
        return redirect(lista_route)

    if url_prefix:
        if eliminar_usuario_de_staging(username):
            flash(f'🗑️ Usuario "{username}" eliminado del simulador.', 'success')
        else:
            flash('Error: Usuario no encontrado en el simulador.', 'error')
    else:
        if username in usuarios_db:
            del usuarios_db[username]
            guardar_datos()
            flash(f'🗑️ Usuario "{username}" ha sido eliminado permanentemente.', 'success')
        else:
            flash('Error: Usuario no encontrado.', 'error')

    return redirect(lista_route)
@app.route('/marcar_recibido', methods=['POST'])
def marcar_recibido():
    if session.get('rol') not in ['supremo', 'recaudador']: return redirect(url_for('login'))
    
    cobrador = request.form.get('cobrador')
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    usuario_sesion = session.get('usuario').capitalize()
    
    # Recibimos los nuevos datos del formulario
    try:
        monto_recibido = float(request.form.get('monto_recibido', 0))
    except:
        monto_recibido = 0.0
        
    metodo_pago = request.form.get('metodo_pago', 'Efectivo')
    
    monto_restante = monto_recibido
    count_liquidados = 0
    
    # Filtramos los registros del cobrador que están listos para liquidar y no han sido liquidados
    registros_a_liquidar = [r for r in registros if r.get('asignado_a') == cobrador and not r.get('liquidado', False) and r['estado'] in ['retirado', 'fallido', 'fallido_revision', 'fusionado', 'saldado', ESTADO_PENDIENTE_CRUCE]]
    
    for r in registros_a_liquidar:
        # Solo los 'retirado' suman dinero real que el cobrador tiene en mano y debe entregar
        if r['estado'] == 'retirado':
            try:
                monto_registro = float(r['monto'])
            except:
                monto_registro = 0.0
                
            if monto_restante >= monto_registro:
                # Pago completo de este código
                r['liquidado'] = True
                r['historial'].append(f"[{hora_actual}] 💼 Liquidado vía {metodo_pago} por {usuario_sesion}.")
                monto_restante -= monto_registro
                count_liquidados += 1
            elif monto_restante > 0:
                # Pago parcial: descuenta lo que se pagó, pero NO se liquida (se queda para mañana)
                nuevo_saldo = round(monto_registro - monto_restante, 2)
                r['monto'] = str(nuevo_saldo)
                r['historial'].append(f"[{hora_actual}] ⚠️ Abono parcial de ${round(monto_restante, 2)} vía {metodo_pago}. Queda debiendo ${nuevo_saldo}.")
                monto_restante = 0
            else:
                # Ya no queda dinero del pago, este registro se queda intacto para cobrarse mañana
                pass
        else:
            # Si son fallidos o deudas, no implican efectivo físico. Se liquidan automáticamente para limpiar la pantalla.
            r['liquidado'] = True
            r['historial'].append(f"[{hora_actual}] 💼 Auditado y cerrado por {usuario_sesion}.")
            count_liquidados += 1

    # GUARDAR RECIBO EN EL HISTORIAL GLOBAL DE RECAUDACIÓN
    if monto_recibido > 0:
        nuevo_pago = {
            'id_pago': len(historial_pagos) + 1,
            'fecha': hora_ecuador().strftime("%d/%m/%Y %H:%M"),
            'cobrador': cobrador.capitalize(),
            'monto': f"{monto_recibido:.2f}",
            'metodo': metodo_pago,
            'tipo': 'Liquidación Total' if monto_restante == 0 else 'Abono Parcial',
            'receptor': usuario_sesion
        }
        historial_pagos.insert(0, nuevo_pago)

    guardar_datos()
    
    if monto_restante == 0:
        flash(f'✅ Se procesó el pago en {metodo_pago}. Códigos totalmente liquidados: {count_liquidados}.', 'success')
    else:
        # Si pagó de más, le avisamos al recaudador
        flash(f'✅ Pago procesado en {metodo_pago}. Códigos liquidados: {count_liquidados}. Hubo un sobrante de ${round(monto_restante, 2)}.', 'success')
        
    return redirect(request.referrer)

_almacen_fichas = None


def almacen_fichas():
    global _almacen_fichas
    if _almacen_fichas is None:
        # PostgreSQL en producción; archivo transaccional junto a los JSON en modo local.
        motor = engine or create_engine('sqlite:///' + os.path.join(
            os.path.dirname(os.path.abspath(DATA_FILE)), 'fichas_clientes.sqlite3').replace('\\', '/'))
        _almacen_fichas = AlmacenFichas(motor)
    return _almacen_fichas


def usuario_actual_fichas():
    """Relee la autorización guardada: una cookie antigua no mantiene permisos retirados."""
    if hasattr(g, 'usuario_fichas'):
        return g.usuario_fichas
    g.usuario_fichas = {}
    username = session.get('usuario')
    if not username or session.get('entorno') != 'produccion' or es_entorno_staging():
        return g.usuario_fichas
    try:
        if SessionLocal:
            with SessionLocal() as db:
                usuario = db.get(DBUsuario, username)
                if usuario:
                    g.usuario_fichas = {'rol': usuario.rol, 'permisos': usuario.permisos or [], 'estado': usuario.estado}
        elif os.path.exists(DATA_FILE):
            with open(DATA_FILE, encoding='utf-8') as archivo:
                g.usuario_fichas = json.load(archivo).get('usuarios_db', {}).get(username, {})
        else:
            g.usuario_fichas = usuarios_db.get(username, {})
    except Exception:
        app.logger.exception('No se pudo comprobar la autorización de fichas')
    return g.usuario_fichas


def puede_revisar_cobradores():
    # Willy es el nombre visible. El acceso depende de la cuenta de producción.
    if session.get('usuario') != 'guillermo' or session.get('entorno') != 'produccion' or es_entorno_staging():
        return False
    actual = usuario_actual_fichas()
    return actual.get('estado') == 'Activo' and actual.get('rol') == 'recaudador'


def datos_revision_cobradores(dia):
    if not SessionLocal:
        return revision_del_dia(db_registros(), db_usuarios(), dia)

    # Consultar cajas guardadas, incluso si el cobro se hizo en otro proceso.
    with SessionLocal() as db:
        usuarios = {u.username: u._mapping for u in db.query(
            DBUsuario.username, DBUsuario.nombre, DBUsuario.rol, DBUsuario.estado, DBUsuario.permisos
        ).order_by(DBUsuario.username)}
        marca = dia.strftime('%d/%m/%Y')
        filas = db.query(
            DBRegistro.id, DBRegistro.fecha, DBRegistro.banco, DBRegistro.monto,
            DBRegistro.asignado_a, DBRegistro.estado, DBRegistro.historial,
            DBRegistro.usuario, DBRegistro.celular, DBRegistro.es_prueba,
            DBRegistro.codigo_prueba, DBRegistro.entorno_staging
        ).filter(
            DBRegistro.estado == 'retirado',
            DBRegistro.fecha.startswith(marca) | DBRegistro.historial.cast(Text).contains('[' + marca + ' ')
        ).order_by(DBRegistro.id)
        return revision_del_dia((r._mapping for r in filas), usuarios, dia)


@app.get('/revision-cobradores')
def revision_cobradores():
    if not puede_revisar_cobradores():
        abort(403)
    ahora = hora_ecuador()
    grupos = datos_revision_cobradores(ahora.date())
    cierre = (ahora + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    plantilla = '_tarjetas_revision.html' if request.args.get('parcial') == '1' else 'revision_cobradores.html'
    respuesta = Response(render_template(
        plantilla, grupos=grupos, dia=ahora.date().isoformat(),
        milisegundos_cierre=max(0, int((cierre - hora_ecuador()).total_seconds() * 1000)),
        nombre_sesion=db_usuarios().get(session['usuario'], {}).get('nombre') or session['usuario'],
        permite_cobrar='procesar_retiros' in (usuario_actual_fichas().get('permisos') or []),
    ), mimetype='text/html')
    respuesta.headers['Cache-Control'] = 'private, no-store'
    return respuesta


def permisos_fichas():
    usuario = usuario_actual_fichas()
    if not usuario or usuario.get('estado', 'Activo') != 'Activo':
        return False, False
    editar = usuario.get('rol') == 'supremo' or PERMISO_FICHAS in (usuario.get('permisos') or [])
    return editar or usuario.get('rol') == 'reportes', editar


def contexto_regreso_ficha():
    # Construye un destino local, nunca redirige a una URL recibida del navegador.
    return {k: request.values.get(k, '') for k in ('cliente', 'fecha_desde', 'fecha_hasta', 'pagina')}


def registros_de_ficha(ficha_id):
    perfiles, por_registro, _ = crear_catalogo(registros, enlaces_db)
    if ficha_id not in perfiles:
        abort(404)
    propios = [r for r in registros if any(i['id'] == ficha_id for i in por_registro.get(str(r.get('id')), []))]
    return perfiles[ficha_id], propios


@app.route('/clientes/<ficha_id>', methods=['GET', 'POST'])
def ficha_cliente(ficha_id):
    consultar, editar = permisos_fichas()
    if not consultar or (request.method == 'POST' and not editar):
        abort(403)
    identidad, propios = registros_de_ficha(ficha_id)
    regreso = contexto_regreso_ficha()
    error, codigo = None, 200
    try:
        ficha = almacen_fichas().obtener(ficha_id)
    except Exception:
        app.logger.exception('No se pudo leer la ficha')
        return 'No se pudo cargar la ficha. Intenta nuevamente.', 503
    ficha_guardada = dict(ficha)

    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not secrets.compare_digest(token, session.get('csrf_fichas', '')):
            abort(400, description='El formulario venció. Recarga la ficha antes de guardar.')
        nombre = request.form.get('nombre', '').strip()
        telefono = request.form.get('telefono', '').strip()
        if len(nombre) > 150 or any(ord(c) < 32 for c in nombre):
            error, codigo = 'El nombre debe tener como máximo 150 caracteres y una sola línea.', 400
        elif telefono and (len(telefono) > 40 or not re.fullmatch(r'\+?[0-9\s().-]+', telefono) or not 5 <= len(re.sub(r'\D', '', telefono)) <= 20):
            error, codigo = 'Escribe un teléfono válido o deja el campo vacío.', 400
        else:
            try:
                version = int(request.form.get('version', '-1'))
                almacen_fichas().guardar(identidad, nombre, telefono, session['usuario'], version)
            except ValueError:
                error, codigo = 'El formulario no es válido. Recarga la ficha.', 400
            except ConflictoFicha as ex:
                error, codigo = str(ex), 409
            except Exception:
                app.logger.exception('No se pudo guardar la ficha; transacción revertida')
                error, codigo = 'No se guardaron los cambios. Intenta nuevamente.', 503
            else:
                flash('Ficha guardada correctamente.', 'success')
                return redirect(url_for('ficha_cliente', ficha_id=ficha_id, **regreso,
                                        historial_desde=request.form.get('historial_desde', ''),
                                        historial_hasta=request.form.get('historial_hasta', ''),
                                        historial_estado=request.form.get('historial_estado', '')))
        # Conserva lo escrito sin presentarlo como datos guardados.
        ficha = dict(ficha, nombre=nombre, telefono=telefono)

    desde = request.values.get('historial_desde', '')
    hasta = request.values.get('historial_hasta', '')
    estado = request.values.get('historial_estado', '')
    estados = sorted({r.get('estado') for r in propios if r.get('estado')})
    fechas = {}
    for campo, valor in (('desde', desde), ('hasta', hasta)):
        try:
            fechas[campo] = datetime.strptime(valor, '%Y-%m-%d').date() if valor else None
        except ValueError:
            error, codigo = 'Revisa las fechas del historial.', 400
    if fechas.get('desde') and fechas.get('hasta') and fechas['desde'] > fechas['hasta']:
        error, codigo = 'La fecha inicial debe ser anterior o igual a la final.', 400

    def fecha_registro(r):
        try:
            return datetime.strptime(r.get('fecha', ''), '%d/%m/%Y %H:%M')
        except (TypeError, ValueError):
            return datetime.min

    historial = []
    if codigo != 400 or request.method == 'POST':
        for registro in propios:
            fecha = fecha_registro(registro).date()
            if fechas.get('desde') and fecha < fechas['desde']:
                continue
            if fechas.get('hasta') and fecha > fechas['hasta']:
                continue
            if estado and registro.get('estado') != estado:
                continue
            historial.append(registro)
    historial.sort(key=fecha_registro, reverse=True)
    session.setdefault('csrf_fichas', secrets.token_urlsafe(32))
    actualizado_en_local = ''
    if ficha_guardada.get('actualizado_en'):
        actualizado_en_local = datetime.fromisoformat(ficha_guardada['actualizado_en']).astimezone(
            timezone(timedelta(hours=-5))).strftime('%d/%m/%Y %H:%M')
    return render_template('ficha_cliente.html', identidad=identidad, ficha=ficha,
                           ficha_guardada=ficha_guardada,
                           actualizado_en_local=actualizado_en_local,
                           historial=historial, estados=estados, regreso=regreso,
                           volver_url=url_for('vista_reportes', vista='usuario', **regreso),
                           historial_desde=desde, historial_hasta=hasta, historial_estado=estado,
                           error=error, abrir_editor=request.method == 'POST',
                           csrf_token=session['csrf_fichas']), codigo


@app.route('/clientes/<ficha_id>/comprobantes/<filename>')
def comprobante_ficha(ficha_id, filename):
    if not permisos_fichas()[0]:
        abort(403)
    _, propios = registros_de_ficha(ficha_id)
    nombres = {nombre.strip() for r in propios for campo in ('imagen', 'imagen_fallo')
               for nombre in (r.get(campo) or '').split(',') if nombre.strip()}
    if filename not in nombres:
        abort(404)
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


@app.route('/reportes', endpoint='vista_reportes')
def vista_reportes_produccion():
    return vista_reportes(url_prefix='')

def vista_reportes(url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    usuario_actual = usuario_actual_fichas() if not url_prefix else {}
    mis_permisos = (usuario_actual.get('permisos') or []) if not url_prefix else session.get('permisos', [])
    rol_actual = usuario_actual.get('rol') if not url_prefix else session.get('rol')
    puede_ver_fichas = permisos_fichas()[0] if not url_prefix else False
    reportes_completos = rol_actual in ('supremo', 'reportes') or 'ver_reportes' in mis_permisos
    if not reportes_completos and not puede_ver_fichas:
        abort(403)
    if not url_prefix and usuario_actual.get('estado', 'Activo') != 'Activo':
        abort(403)

    regs = db_registros()
    users = db_usuarios()

    lista_clientes = sorted(list(set(r['usuario'] for r in regs if r.get('usuario'))))
    lista_estados = sorted(list(set(r['estado'] for r in regs if r.get('estado'))))
    lista_sucursales = sorted(list(set(r['banco'] for r in regs if r.get('banco'))))
    
    vista = request.args.get('vista', 'completados' if reportes_completos else 'usuario')
    if not reportes_completos and vista != 'usuario':
        return redirect(url_for('vista_reportes', vista='usuario'))

    fichas_por_registro, fichas_pendientes, contactos = {}, {}, {}
    if vista == 'usuario' and puede_ver_fichas:
        _, fichas_por_registro, fichas_pendientes = crear_catalogo(regs, enlaces_db)
        try:
            contactos = almacen_fichas().contactos()
        except Exception:
            app.logger.exception('No se pudieron consultar los contactos')
            return 'No se pudo cargar la búsqueda de contactos. Intenta nuevamente.', 503
    
    filtro_cobrador = request.args.get('cobrador', '')
    filtro_valor = request.args.get('valor', '')
    filtro_cliente = request.args.get('cliente', '')
    filtro_estado = request.args.get('estado_filtro', '')
    filtro_sucursal = request.args.get('sucursal', '')
    filtro_fecha_desde = request.args.get('fecha_desde', '')
    filtro_fecha_hasta = request.args.get('fecha_hasta', '')
    
    fecha_desde_obj = None
    fecha_hasta_obj = None
    if filtro_fecha_desde:
        try: fecha_desde_obj = datetime.strptime(filtro_fecha_desde, "%Y-%m-%d")
        except: pass
    if filtro_fecha_hasta:
        try: fecha_hasta_obj = datetime.strptime(filtro_fecha_hasta, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except: pass

    # --- NUEVA LÓGICA DE FILTRADO EXACTO ---
    def pasa_filtros_basicos(r):
        # 1. Filtro por cliente (Para Completados, Historial y Por Usuario)
        if vista in ['completados', 'historial', 'usuario'] and filtro_cliente:
            if vista == 'usuario':
                if not coincide_busqueda(r, filtro_cliente, fichas_por_registro.get(str(r.get('id')), []), contactos):
                    return False
            elif r.get('usuario') != filtro_cliente:
                return False
            
        # 2. Filtro por cobrador
        if vista == 'cobradores' and filtro_cobrador:
            if r.get('asignado_a') != filtro_cobrador: return False
            
        # 3. Filtro por valor
        if vista == 'valor' and filtro_valor:
            if str(r.get('monto')) != filtro_valor: return False
            
        # 4. Filtro por estado
        if vista == 'estado' and filtro_estado:
            if r.get('estado') != filtro_estado: return False
            
        # 5. Filtro por sucursal / forma de pago
        if vista == 'sucursal' and filtro_sucursal:
            if r.get('banco') != filtro_sucursal: return False

        # 6. Filtro por fechas (APLICA SIEMPRE A TODO)
        try:
            fecha_registro_obj = datetime.strptime(r['fecha'], "%d/%m/%Y %H:%M")
            if fecha_desde_obj and fecha_registro_obj < fecha_desde_obj: return False
            if fecha_hasta_obj and fecha_registro_obj > fecha_hasta_obj: return False
        except: 
            pass
            
        return True

    metricas_cobradores = {}
    datos_grafico = {'labels': [], 'exitos': [], 'fallos': []}
    
    if vista == 'metricas':
        for r in regs:
            if r['estado'] == 'retirado' and r.get('asignado_a'):
                cob = r['asignado_a']
                if cob not in metricas_cobradores:
                    metricas_cobradores[cob] = {'exitos': 0, 'tiempo_total': 0, 'fallos': 0, 'bancos': {}}
                
                metricas_cobradores[cob]['exitos'] += 1
                metricas_cobradores[cob]['tiempo_total'] += r.get('minutos_demora', 0)
                
                b_real = r.get('banco_real_retiro', r.get('banco', 'Desconocido')).upper()
                if b_real not in metricas_cobradores[cob]['bancos']:
                    metricas_cobradores[cob]['bancos'][b_real] = 0
                metricas_cobradores[cob]['bancos'][b_real] += 1
                
            elif r['estado'] in ['fallido', 'fallido_revision'] and r.get('asignado_a'):
                cob = r['asignado_a']
                if cob not in metricas_cobradores:
                    metricas_cobradores[cob] = {'exitos': 0, 'tiempo_total': 0, 'fallos': 0, 'bancos': {}}
                metricas_cobradores[cob]['fallos'] += 1
                
        for cob, m in metricas_cobradores.items():
            m['promedio'] = round(m['tiempo_total'] / m['exitos'], 1) if m['exitos'] > 0 else 0
            total_gestiones = m['exitos'] + m['fallos']
            m['efectividad'] = round((m['exitos'] / total_gestiones) * 100, 1) if total_gestiones > 0 else 0
            m['banco_favorito'] = max(m['bancos'], key=m['bancos'].get) if m.get('bancos') else 'N/A'

        hoy = hora_ecuador()
        ultimos_7_dias = [(hoy - timedelta(days=i)).strftime("%d/%m/%Y") for i in range(6, -1, -1)]
        labels_grafico = [(hoy - timedelta(days=i)).strftime("%d %b") for i in range(6, -1, -1)] 
        
        exitos_por_dia = [0] * 7
        fallos_por_dia = [0] * 7

        for r in regs:
            try:
                fecha_corta = r['fecha'].split(' ')[0]
                if fecha_corta in ultimos_7_dias:
                    idx = ultimos_7_dias.index(fecha_corta)
                    if r['estado'] == 'retirado':
                        exitos_por_dia[idx] += 1
                    elif r['estado'] in ['fallido', 'fallido_revision']:
                        fallos_por_dia[idx] += 1
            except:
                pass
        
        datos_grafico['labels'] = labels_grafico
        datos_grafico['exitos'] = exitos_por_dia
        datos_grafico['fallos'] = fallos_por_dia

    # APLICANDO FILTROS COMPLETOS A LAS TABLAS
    exitosos = [r for r in regs if r['estado'] == 'retirado' and pasa_filtros_basicos(r)]
    no_exitosos_raw = [r for r in regs if r['estado'] in ESTADOS_DEUDA_HISTORIAL and pasa_filtros_basicos(r)]
    
    deudas_agrupadas = {}
    for r in no_exitosos_raw:
        user = r['usuario']
        if user not in deudas_agrupadas: deudas_agrupadas[user] = []
        deudas_agrupadas[user].append(r)

    if vista == 'historial':
        deudas_agrupadas = ordenar_deudas_agrupadas_por_prioridad(deudas_agrupadas)
        
    cobradores_activos = [u for u, info in users.items() if info['rol'] == 'cobrador' or 'procesar_retiros' in info.get('permisos', [])]
    cobradores_mostrar = [filtro_cobrador] if filtro_cobrador in cobradores_activos else cobradores_activos
    stats_cobradores = {}
    for c in cobradores_mostrar:
        stats_cobradores[c] = {'exitosos': [], 'fallidos': [], 'expirados': []}

    registros_tabla_dinamica = [] 
    
    for r in regs:
        if r['estado'] in ['papelera', 'activo']:
            continue
            
        if not pasa_filtros_basicos(r): continue
        
        registros_tabla_dinamica.append(r)
            
        asignado = r.get('asignado_a')
        if asignado in stats_cobradores:
            if r['estado'] == 'retirado':
                stats_cobradores[asignado]['exitosos'].append(r)
            elif r['estado'] in ['fallido', 'fallido_revision', 'fusionado', 'saldado', ESTADO_PENDIENTE_CRUCE]:
                stats_cobradores[asignado]['fallidos'].append(r)
            elif r['estado'] == 'expirado':
                stats_cobradores[asignado]['expirados'].append(r)

    paginacion_usuarios = None
    if vista == 'usuario':
        # Cada usuario conserva todos sus registros filtrados dentro de una sola página.
        usuarios_ordenados = list(dict.fromkeys(r.get('usuario') for r in registros_tabla_dinamica))
        total_usuarios = len(usuarios_ordenados)
        paginas = max(1, (total_usuarios + 9) // 10)
        try:
            pagina = max(1, int(request.args.get('pagina', '1')))
        except (TypeError, ValueError):
            pagina = 1
        pagina = min(pagina, paginas)
        inicio = (pagina - 1) * 10
        total_monto = Decimal('0')
        for r in registros_tabla_dinamica:
            try:
                monto = Decimal(str(r.get('monto', 0)))
                if monto.is_finite():
                    total_monto += monto
            except (InvalidOperation, ValueError):
                pass

        def url_pagina(numero):
            return request.path + '?' + urlencode(dict(
                vista='usuario', cliente=filtro_cliente,
                fecha_desde=filtro_fecha_desde, fecha_hasta=filtro_fecha_hasta,
                pagina=numero))

        numeros_visibles = (range(1, paginas + 1) if paginas <= 7 else
                            sorted({1, paginas, *range(max(1, pagina - 2), min(paginas, pagina + 2) + 1)}))
        paginacion_usuarios = dict(
            pagina=pagina, paginas=paginas, total_usuarios=total_usuarios,
            desde=inicio + 1 if total_usuarios else 0,
            hasta=min(inicio + 10, total_usuarios),
            total_registros=len(registros_tabla_dinamica), total_monto=total_monto,
            paginas_visibles=[dict(numero=n, url=url_pagina(n)) for n in numeros_visibles],
            anterior_url=url_pagina(pagina - 1) if pagina > 1 else None,
            siguiente_url=url_pagina(pagina + 1) if pagina < paginas else None)
        if request.args.get('exportar') != '1':
            usuarios_pagina = set(usuarios_ordenados[inicio:inicio + 10])
            registros_tabla_dinamica = [r for r in registros_tabla_dinamica
                                       if r.get('usuario') in usuarios_pagina]
    
    return render_template('reportes.html', 
                           fichas_por_registro=fichas_por_registro,
                           fichas_pendientes=fichas_pendientes,
                           reportes_completos=reportes_completos,
                           vista=vista,
                           exitosos=exitosos, 
                           no_exitosos=no_exitosos_raw, 
                           deudas_agrupadas=deudas_agrupadas, 
                           stats_cobradores=stats_cobradores,
                           registros_tabla_dinamica=registros_tabla_dinamica,
                           paginacion_usuarios=paginacion_usuarios,
                           cobradores=cobradores_mostrar,
                           metricas=metricas_cobradores,
                           datos_grafico=datos_grafico,
                           todos_cobradores=cobradores_activos, 
                           lista_clientes=lista_clientes,
                           lista_estados=lista_estados,
                           lista_sucursales=lista_sucursales,
                           filtro_cobrador=filtro_cobrador,
                           filtro_valor=filtro_valor,
                           filtro_cliente=filtro_cliente,
                           filtro_estado=filtro_estado,
                           filtro_sucursal=filtro_sucursal,
                           filtro_fecha_desde=filtro_fecha_desde,
                           filtro_fecha_hasta=filtro_fecha_hasta,
                           rol=rol_actual,
                           mi_usuario=session['usuario'],
                           url_prefix=url_prefix,
                           entorno_staging=bool(url_prefix))

@app.route('/trabajador/<nombre>')
def vista_trabajador(nombre):
    return render_vista_trabajador(nombre, url_prefix='')

def render_vista_trabajador(nombre, url_prefix=''):
    bloqueo = asegurar_sesion_simulador() if url_prefix else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    mis_permisos = session.get('permisos', [])
    login_route = f'{url_prefix}/login' if url_prefix else url_for('login')
    if session.get('rol') not in ['supremo', 'cobrador'] and 'procesar_retiros' not in mis_permisos: 
        return redirect(login_route)
        
    nombre = nombre.lower()
    
    if session.get('rol') == 'cobrador' and session.get('usuario') != nombre:
        flash('Tu rol no te permite entrar a la bandeja de otros cobradores.', 'error')
        return redirect(ruta_por_rol(session.get('rol'), session.get('usuario')))
        
    regs = db_registros()
    # 1. Códigos Pendientes
    mis_activos = [r for r in regs if r.get('asignado_a') == nombre and r['estado'] in ['activo', 'expirado']]
    
    # 2. Historial de retiros completados (Agrupados por fecha)
    historial_agrupado = {}
    for r in regs:
        if r.get('asignado_a') == nombre and r['estado'] in ['retirado', 'liquidado', 'saldado']:
            fecha_corta = r.get('fecha', '').split(' ')[0] if r.get('fecha') else 'Sin fecha'
            if fecha_corta not in historial_agrupado:
                historial_agrupado[fecha_corta] = {'total': 0.0, 'registros': []}
            
            historial_agrupado[fecha_corta]['registros'].append(r)
            try:
                historial_agrupado[fecha_corta]['total'] += float(r.get('monto', 0))
            except: pass

    # Ordenar por fecha (más reciente primero)
    try:
        historial_ordenado = dict(sorted(historial_agrupado.items(), key=lambda item: datetime.strptime(item[0], "%d/%m/%Y") if item[0] != 'Sin fecha' else datetime.min, reverse=True))
    except:
        historial_ordenado = historial_agrupado

    mi_estado_disp = db_usuarios().get(nombre, {}).get('disponible', True) if nombre in db_usuarios() else True

    return render_template('trabajador.html', 
                           registros=mis_activos, 
                           historial_agrupado=historial_ordenado,
                           nombre=nombre.capitalize(), 
                           mi_usuario=session['usuario'],
                           mi_estado_disp=mi_estado_disp,
                           rol=session.get('rol'),
                           url_prefix=url_prefix,
                           entorno_staging=bool(url_prefix))
@app.route('/notificar_visto', methods=['POST'])
def notificar_visto():
    return ejecutar_notificar_visto()

def ejecutar_notificar_visto():
    bloqueo = asegurar_sesion_simulador() if es_entorno_staging() else asegurar_sesion_produccion()
    if bloqueo:
        return bloqueo

    if session.get('rol') not in ['supremo', 'cobrador'] and 'procesar_retiros' not in session.get('permisos', []): 
        return jsonify({"error": "No autorizado"}), 403

    data = request.json
    registro_id = data.get('id')
    cobrador_nombre = session.get('usuario').capitalize()
    
    banco = "Desconocido"
    regs = db_registros()
    
    for r in regs:
        if r['id'] == int(registro_id):
            banco = r.get('banco', 'Desconocido').capitalize()
            r['visto_por_cobrador'] = True
            break
            
    guardar_datos()

    if not es_entorno_staging():
        titulo = "👀 Código Visto"
        mensaje = f"El cobrador {cobrador_nombre} ha recibido y visto el código de {banco}."
        admin_users = [u for u, info in db_usuarios().items() if info['rol'] in ['supremo', 'recaudador']]
        for admin in admin_users:
            disparar_alerta_push(admin, titulo, mensaje)

    return jsonify({"status": "ok", "mensaje": "Notificado correctamente"})
# --- RUTA MÁGICA PARA EL SERVICE WORKER ---
# Esto engaña al navegador dándole permiso total al sw.js
@app.route('/sw.js')
def serve_sw():
    import os
    # Forzamos a que busque en la carpeta 'static' física del proyecto
    return send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js')

@app.route('/guardar_suscripcion', methods=['POST'])
def guardar_suscripcion():
    if 'usuario' in session:
        usuario = session['usuario']
        nueva_sub = request.json
        
        # 1. Si no existe o es un dato viejo, lo convertimos a lista para soportar PC + Celular
        if usuario not in suscripciones_push or isinstance(suscripciones_push.get(usuario), dict):
            suscripciones_push[usuario] = []
            
        # 2. Filtramos para no tener dispositivos repetidos exactos
        suscripciones_push[usuario] = [s for s in suscripciones_push[usuario] if s.get('endpoint') != nueva_sub.get('endpoint')]
        
        # 3. Agregamos el nuevo dispositivo
        suscripciones_push[usuario].append(nueva_sub)
        guardar_datos() 
        
    return jsonify({"status": "ok"})

def extraer_nombre_cliente_widget(usuario):
    prefijo = 'WIDGET - '
    if usuario and str(usuario).startswith(prefijo):
        return str(usuario)[len(prefijo):].strip()
    return None

def extraer_nombre_cliente_alex(usuario):
    u = str(usuario or '').strip()
    prefijo_prueba = '🔴 [PRUEBA] '
    if u.startswith(prefijo_prueba):
        u = u[len(prefijo_prueba):]
        if ' - ' in u:
            return u.split(' - ', 1)[1].strip()
    prefijo = 'ALEX - '
    if u.startswith(prefijo):
        return u[len(prefijo):].strip()
    return None

def es_prueba_desde_registro(registro_afectado):
    if es_entorno_staging() or registro_afectado.get('entorno_staging'):
        return True
    primera_linea_historial = registro_afectado.get('historial', [''])[0]
    return "PRUEBA" in primera_linea_historial or registro_afectado.get('es_prueba', False)

def mapear_moneda_desde_banco(banco_str):
    if banco_str in ['bcp', 'interbank', 'bbva', 'scotiabank']:
        return 'PEN'
    if banco_str in ['bnb', 'bisa', 'union', 'banco union']:
        return 'BOB'
    if 'chile' in banco_str or banco_str in ['estado', 'falabella']:
        return 'CLP'
    if 'binance' in banco_str or 'cripto' in banco_str:
        return 'USDT'
    return 'USD'

def notificar_webhook_socio_desde_registro(registro_afectado, estado, referencia_externa=None):
    ref = referencia_externa if referencia_externa is not None else registro_afectado.get('referencia_externa')
    es_prueba = es_prueba_desde_registro(registro_afectado)

    # Extraer banco y mapear moneda para CxC del socio
    banco_str = registro_afectado.get('banco', '').lower().strip()
    moneda_calculada = mapear_moneda_desde_banco(banco_str)

    if registro_afectado.get('origen_socio') == 'alex':
        cliente = extraer_nombre_cliente_alex(registro_afectado.get('usuario', '')) or registro_afectado.get('usuario', 'Widget-Externo')
        disparar_webhook_socio(
            cliente=cliente,
            estado=estado,
            monto=registro_afectado.get('monto'),
            referencia_externa=ref,
            es_prueba=es_prueba,
            banco=banco_str,
            moneda=moneda_calculada,
        )
        return

    nombre_cliente = extraer_nombre_cliente_widget(registro_afectado.get('usuario', ''))
    if nombre_cliente is None:
        nombre_cliente = extraer_nombre_cliente_alex(registro_afectado.get('usuario', ''))
    if nombre_cliente is None and (es_prueba or registro_afectado.get('origen_socio') == 'alex'):
        nombre_cliente = registro_afectado.get('usuario', 'Widget-Externo')
    if nombre_cliente is not None:
        disparar_webhook_socio(
            cliente=nombre_cliente,
            estado=estado,
            monto=registro_afectado.get('monto'),
            referencia_externa=ref,
            es_prueba=es_prueba,
            banco=banco_str,
            moneda=moneda_calculada,
        )
    elif es_prueba:
        disparar_webhook_socio(
            cliente=registro_afectado.get('usuario', 'Widget-Externo'),
            estado=estado,
            monto=registro_afectado.get('monto'),
            referencia_externa=ref,
            es_prueba=True,
            banco=banco_str,
            moneda=moneda_calculada,
        )

def disparar_webhook_fercho(registro, estado_final, host_url, evidencia_url=None):
    """Notifica a Fercho (contrato estricto) en un hilo aparte."""
    external_id = registro.get('referencia_externa')
    if not external_id:
        print('⚠️ Webhook Fercho omitido: registro sin referencia_externa')
        return

    # Extraer banco y mapear moneda
    banco_str = str(registro.get('banco', '')).lower().strip()
    moneda_calculada = mapear_moneda_desde_banco(banco_str)

    # Estandarizar estado para el JSON
    estado_json = 'fallido' if 'FALLIDO' in estado_final else 'completado'

    # Payload enriquecido "Nivel Dios"
    payload = {
        'external_id': external_id, # Retrocompatibilidad
        'estado_final': estado_final, # Retrocompatibilidad
        'referencia_externa': external_id,
        'estado': estado_json,
        'moneda': moneda_calculada,
        'motivo': registro.get('motivo_fallo', 'Motivo no especificado'),
        'retirador': registro.get('asignado_a', 'No asignado').capitalize()
    }

    # Agregar link absoluto a la foto de evidencia si existe
    if estado_final in ('FALLIDO', 'FALLIDO_REVISION'):
        if evidencia_url:
            payload['evidencia'] = evidencia_url
        elif registro.get('imagen_fallo'):
            primera_imagen = registro['imagen_fallo'].split(',')[0].strip()
            # Se genera la URL absoluta usando el host_url del request
            payload['evidencia'] = host_url.rstrip('/') + url_for('ver_imagen', filename=primera_imagen)

    headers = _headers_para_webhook_socio(FERCHO_WEBHOOK_URL)

    payload_copia = dict(payload)
    headers_copia = dict(headers)
    url_copia = FERCHO_WEBHOOK_URL

    def enviar_en_hilo():
        try:
            response = requests.post(url_copia, json=payload_copia, headers=headers_copia, timeout=10)
            print(f"✅ Webhook Fercho ({estado_final}) → {external_id}: HTTP {response.status_code}")
        except Exception as ex:
            print(f"❌ Error webhook Fercho ({estado_final}) → {external_id}:", repr(ex))

    import threading
    threading.Thread(target=enviar_en_hilo, daemon=True).start()

def _normalizar_url_webhook(url):
    return (url or '').strip().rstrip('/')

def _es_url_webhook_fercho(webhook_url):
    url_norm = _normalizar_url_webhook(webhook_url)
    fercho_url = _normalizar_url_webhook(os.environ.get('SOCIO_URL_FERCHO', ''))
    if fercho_url and url_norm == fercho_url:
        return True
    return url_norm == _normalizar_url_webhook(FERCHO_WEBHOOK_URL)

def _headers_para_webhook_socio(webhook_url):
    if _es_url_webhook_fercho(webhook_url):
        return {
            'Content-Type': 'application/json',
            'X-WEBHOOK-KEY': os.environ.get('RETIROS_WEBHOOK_KEY', ''),
        }
    return {'X-API-Key': WEBHOOK_SOCIO_API_KEY}

def disparar_webhook_socio(cliente, estado, monto, referencia_externa=None, es_prueba=False, banco=None, moneda=None, webhook_url=None):
    """Envía la notificación automática al ERP del socio con el rastreador asignado."""
    webhook_url = webhook_url or os.environ.get('WEBHOOK_SOCIO_URL') or WEBHOOK_SOCIO_URL
    webhook_url = webhook_url.strip()
    if not webhook_url:
        print("⚠️ WEBHOOK_SOCIO_URL no configurada en las variables de entorno.")
        return False

    if es_entorno_staging():
        es_prueba = True

    payload = {
        "cliente": cliente,
        "estado": estado,
        "monto": monto,
        "referencia_externa": referencia_externa,
        "es_prueba": es_prueba,
        "banco": banco,
        "moneda": moneda,
    }
    headers = _headers_para_webhook_socio(webhook_url)

    def enviar_en_hilo():
        try:
            response = requests.post(webhook_url, json=payload, headers=headers, timeout=10)
            print(f"📡 Webhook enviado. Status: {response.status_code}")
        except Exception as e:
            print(f"❌ Error al disparar el webhook: {str(e)}")

    threading.Thread(target=enviar_en_hilo, daemon=True).start()
    return True

def _escapar_html_telegram(texto):
    return html_lib.escape(str(texto if texto is not None else ''), quote=False)

def obtener_jefes_con_telegram():
    """Supremo/Recaudador con telegram_id válido (consulta fresca a DB si hay Postgres)."""
    roles_ok = {'supremo', 'recaudador'}
    jefes = []

    if SessionLocal:
        session_db = SessionLocal()
        try:
            filas = session_db.query(DBUsuario).filter(
                DBUsuario.telegram_id.isnot(None),
                DBUsuario.telegram_id != '',
            ).all()
            for u in filas:
                if str(u.rol or '').strip().lower() not in roles_ok:
                    continue
                tid = str(u.telegram_id or '').strip()
                if not tid:
                    continue
                jefes.append({
                    'username': u.username,
                    'telegram_id': tid,
                    'nombre': u.nombre or u.username,
                    'rol': u.rol,
                })
        finally:
            session_db.close()
    else:
        for username, info in (db_usuarios() or {}).items():
            if str(info.get('rol') or '').strip().lower() not in roles_ok:
                continue
            tid = str(info.get('telegram_id') or '').strip()
            if not tid:
                continue
            jefes.append({
                'username': username,
                'telegram_id': tid,
                'nombre': info.get('nombre') or username,
                'rol': info.get('rol'),
            })

    return jefes

def disparar_telegram_chat_id(chat_id, mensaje, etiqueta='directo'):
    """Envía por chat_id sin depender del lookup por username."""
    if not TELEGRAM_BOT_TOKEN:
        return
    chat_id = str(chat_id or '').strip()
    if not chat_id:
        return

    token = TELEGRAM_BOT_TOKEN
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": mensaje, "parse_mode": "HTML"}

    def enviar_en_hilo():
        try:
            response = requests.post(url, json=payload, timeout=10)
            print(f"✅ Telegram → {etiqueta} ({chat_id}): HTTP {response.status_code} | {response.text[:180]}")
        except Exception as ex:
            print(f"❌ Error Telegram → {etiqueta}:", repr(ex))

    threading.Thread(target=enviar_en_hilo, daemon=True).start()

def disparar_alerta_telegram(usuario_destino, mensaje):
    """Envía alerta nativa por Telegram en un hilo aparte (no bloquea Flask)."""
    if not TELEGRAM_BOT_TOKEN:
        return

    info = db_usuarios().get(usuario_destino) or {}
    chat_id = str(info.get('telegram_id') or '').strip()
    if not chat_id:
        print(f"⚠️ Telegram omitido: {usuario_destino} no tiene telegram_id")
        return

    disparar_telegram_chat_id(chat_id, mensaje, etiqueta=usuario_destino)

def disparar_alerta_push(usuario_destino, titulo, mensaje):
    """Dispara la notificación push en un hilo secundario para no bloquear Flask."""
    disparar_alerta_telegram(usuario_destino, f"{titulo}\n{mensaje}")

    subs = suscripciones_push.get(usuario_destino)
    if not subs:
        print(f"No hay suscripción guardada para {usuario_destino}")
        return

    if isinstance(subs, dict):
        subs = [subs]

    if not VAPID_PRIVATE_KEY:
        print("⚠️ No hay VAPID_PRIVATE_KEY configurada. Omitiendo push.")
        return

    payload = json.dumps({
        "title": titulo,
        "body": mensaje,
        "titulo": titulo,
        "mensaje": mensaje,
        "icon": "/static/flujo-notificacion.png",
        "url": "/"
    })

    subs_copia = list(subs)

    def enviar_en_hilo():
        for sub in subs_copia:
            try:
                webpush(
                    subscription_info=sub,
                    data=payload,
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims=VAPID_CLAIMS,
                    ttl=28800,
                    headers={"Urgency": "high"}
                )
                print(f"✅ Push enviado con éxito a un dispositivo de {usuario_destino}")
            except WebPushException as ex:
                status = getattr(getattr(ex, 'response', None), 'status_code', None)
                print(f"❌ WebPushException a {usuario_destino} (status {status}):", repr(ex))
                if status in (404, 410):
                    endpoint = sub.get('endpoint')
                    if usuario_destino in suscripciones_push:
                        suscripciones_push[usuario_destino] = [
                            s for s in suscripciones_push[usuario_destino]
                            if s.get('endpoint') != endpoint
                        ]
                        guardar_datos()
                        print(f"🗑️ Suscripción inválida eliminada para {usuario_destino}")
            except Exception as ex:
                print(f"❌ Error enviando push a {usuario_destino}:", repr(ex))

    threading.Thread(target=enviar_en_hilo, daemon=True).start()
@app.route('/reset_push')
def reset_push():
    if session.get('rol') != 'supremo': return "No autorizado"
    suscripciones_push.clear() # Borra todos los permisos viejos
    guardar_datos()
    return "✅ Todas las suscripciones push viejas han sido borradas de la base de datos. Pide a tus cobradores que le den a la campanita otra vez."
@app.route('/limpiar_fantasmas')
def limpiar_fantasmas():
    # Esto vacía la lista de permisos corruptos y guarda los cambios en el disco duro
    suscripciones_push.clear()
    guardar_datos()
    return "✅ ¡Base de datos de notificaciones limpia! Dile a tus cobradores que vuelvan a activar la campanita."
@app.route('/recuperar_expirado', methods=['POST'])
def recuperar_expirado():
    rol = session.get('rol')
    mis_permisos = session.get('permisos', [])
    
    # Validación básica para acceder a la función
    if rol not in ['supremo', 'reportes'] and 'ver_reportes' not in mis_permisos: 
        return redirect(url_for('login'))
        
    registro_id = int(request.form.get('id'))
    hora_actual = hora_ecuador().strftime('%d/%m/%Y %H:%M')
    
    for r in registros:
        if r['id'] == registro_id:
            
            # 🛑 DOBLE CANDADO DE SEGURIDAD: Si es deuda, SOLO SUPREMO puede recuperarlo
            if r['estado'] in ['fallido', 'fallido_revision'] and rol != 'supremo':
                flash('❌ Acción denegada: Solo el rango Supremo puede recuperar códigos caídos.', 'error')
                return redirect(request.referrer)

            # Si pasa la seguridad, recuperamos el código
            if r['estado'] in ['expirado', 'fallido', 'fallido_revision']:
                r['estado'] = 'activo'
                r['asignado_a'] = None
                r['asignacion_estado'] = 'no_asignado'
                r['visto_por_cobrador'] = False
                
                # Le damos el tiempo extra correspondiente a su banco
                horas_extra = 3 if r.get('banco') in ['pichincha', 'produbanco'] else (12 if r.get('banco') == 'guayaquil' else 2.5)
                r['expira_timestamp'] = time.time() + (horas_extra * 3600)
                
                r['historial'].append(f"[{hora_actual}] ♻️ Recuperado a Retiros Activos por {session['usuario'].capitalize()}.")
                break
                
    guardar_datos()
    flash('✅ Código recuperado. Ha regresado a Retiros Activos sin asignación.', 'success')
    return redirect(request.referrer)
@app.route('/eliminar_grupo', methods=['POST'])
def eliminar_grupo():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') != 'supremo' and 'gestionar_grupos' not in mis_permisos: 
        return redirect(url_for('login'))
        
    grupo_a_borrar = request.form.get('grupo')
    
    if grupo_a_borrar and grupo_a_borrar in grupos_creados:
        # 1. Lo borramos de la lista de grupos creados
        grupos_creados.remove(grupo_a_borrar)
        
        # 2. Todos los clientes que estaban en este grupo regresan a "General"
        contador = 0
        for token, data in enlaces_db.items():
            if data.get('grupo') == grupo_a_borrar:
                data['grupo'] = 'General'
                contador += 1
                
        guardar_datos()
        flash(f'🗑️ Grupo "{grupo_a_borrar}" eliminado. {contador} clientes regresaron a General.', 'success')
    else:
        flash('Error: El grupo no existe o es inválido.', 'error')
        
    return redirect(url_for('vista_grupos'))
# --- AÑADIR ESTA NUEVA RUTA EN APP.PY ---
@app.route('/toggle_disponibilidad', methods=['POST'])
def toggle_disponibilidad():
    mis_permisos = session.get('permisos', [])
    if session.get('rol') not in ['supremo', 'cobrador'] and 'procesar_retiros' not in mis_permisos: 
        return jsonify({"error": "No autorizado"}), 403
        
    usuario = session.get('usuario')
    if usuario in usuarios_db:
        # Si no existe la clave, por defecto asumimos que estaba disponible (True)
        estado_actual = usuarios_db[usuario].get('disponible', True)
        usuarios_db[usuario]['disponible'] = not estado_actual
        guardar_datos()
        
        nuevo_estado = "🟢 Disponible" if usuarios_db[usuario]['disponible'] else "🔴 No Disponible"
        return jsonify({"status": "ok", "estado": usuarios_db[usuario]['disponible'], "mensaje": f"Estado cambiado a: {nuevo_estado}"})
    
    return jsonify({"error": "Usuario no encontrado"}), 404

@app.route('/toggle_pool_auto', methods=['POST'])
def toggle_pool_auto():
    if session.get('rol') != 'supremo':
        return jsonify({"error": "No autorizado"}), 403

    data = request.get_json(silent=True) or {}
    username = (data.get('username') or request.form.get('username') or '').strip().lower()
    if not username:
        return jsonify({"error": "Falta el username del cobrador"}), 400

    if username not in usuarios_db:
        return jsonify({"error": "Usuario no encontrado"}), 404

    estado_actual = usuarios_db[username].get('auto_asignable', False)
    usuarios_db[username]['auto_asignable'] = not estado_actual
    guardar_datos()

    activo = usuarios_db[username]['auto_asignable']
    return jsonify({
        "status": "ok",
        "estado": activo,
        "mensaje": f"Pool Autoasignación: {'🟢 Activo' if activo else '🔴 Inactivo'} para {username}",
    })

# ==========================================
# 🧪 SIMULADOR CERRADO (/pruebas)
# ==========================================
pruebas_bp = Blueprint('pruebas', __name__, url_prefix='/pruebas')

@pruebas_bp.before_request
def sembrar_simulador_si_vacio():
    asegurar_datos_simulador()

@pruebas_bp.route('/login', methods=['GET', 'POST'])
def login_pruebas():
    return vista_login(url_prefix='/pruebas')

@pruebas_bp.route('/logout')
def logout_pruebas():
    session.clear()
    return redirect('/pruebas/login')

@pruebas_bp.route('/admin')
def admin_pruebas():
    return vista_admin(url_prefix='/pruebas')

@pruebas_bp.route('/asignar', methods=['POST'])
def asignar_pruebas():
    return ejecutar_asignar(url_prefix='/pruebas')

@pruebas_bp.route('/trabajador/<nombre>')
def trabajador_pruebas(nombre):
    return render_vista_trabajador(nombre, url_prefix='/pruebas')

@pruebas_bp.route('/sincronizar_usuarios')
def sincronizar_usuarios_pruebas():
    if not usuarios_db:
        flash('⚠️ No hay usuarios de producción para copiar.', 'error')
        return redirect('/pruebas/login')
    sincronizar_usuarios_desde_produccion()
    flash('✅ Sincronización exitosa. Ya puedes entrar con tu contraseña real.', 'success')
    return redirect('/pruebas/login')

@pruebas_bp.route('/usuarios')
def usuarios_pruebas_view():
    return vista_lista_usuarios(url_prefix='/pruebas')

@pruebas_bp.route('/usuarios/crear', methods=['GET', 'POST'])
def crear_usuario_pruebas():
    return vista_crear_usuario(url_prefix='/pruebas')

@pruebas_bp.route('/editar_usuario', methods=['POST'])
def editar_usuario_pruebas():
    return ejecutar_editar_usuario(url_prefix='/pruebas')

@pruebas_bp.route('/eliminar_usuario', methods=['POST'])
def eliminar_usuario_pruebas():
    return ejecutar_eliminar_usuario(url_prefix='/pruebas')

@pruebas_bp.route('/reportes')
def reportes_pruebas():
    return vista_reportes(url_prefix='/pruebas')

@pruebas_bp.route('/papelera')
def papelera_pruebas():
    return render_vista_papelera(url_prefix='/pruebas')

@pruebas_bp.route('/grupos')
def grupos_pruebas():
    bloqueo = asegurar_sesion_simulador()
    if bloqueo:
        return bloqueo
    flash('El módulo de grupos no está disponible en el simulador. Usa Retiros Activos o Reportes.', 'error')
    return redirect('/pruebas/admin')

@pruebas_bp.route('/eliminar_registro', methods=['POST'])
def eliminar_registro_pruebas():
    return eliminar_registro()

@pruebas_bp.route('/mover_papelera', methods=['POST'])
def mover_papelera_pruebas():
    return mover_papelera()

@pruebas_bp.route('/marcar_retirado', methods=['POST'])
def marcar_retirado_pruebas():
    return ejecutar_marcar_retirado()

@pruebas_bp.route('/marcar_fallido', methods=['POST'])
def marcar_fallido_pruebas():
    return ejecutar_marcar_fallido()

@pruebas_bp.route('/notificar_visto', methods=['POST'])
def notificar_visto_pruebas():
    return ejecutar_notificar_visto()

@pruebas_bp.route('/api/v1/saldar_deuda_externa', methods=['POST'])
def api_saldar_deuda_pruebas():
    data = request.get_json()
    if not data or 'cliente' not in data:
        return jsonify({"error": "Faltan datos requeridos (cliente)"}), 400

    modificados = procesar_cruce_deuda_socio(data['cliente'], es_entorno_prueba=True)
    return jsonify({"success": True, "registros_saldados": modificados, "mensaje": "Deudas de PRUEBA cruzadas exitosamente."})

@pruebas_bp.route('/api/webhook/erp/pago-aprobado', methods=['POST'])
def webhook_erp_pago_aprobado_pruebas():
    return ejecutar_webhook_erp_pago_aprobado()

@pruebas_bp.route('/api/v1/recibir_ticket_socio', methods=['POST'])
def recibir_ticket_socio_pruebas():
    return recibir_ticket_socio()

app.register_blueprint(pruebas_bp)

@app.route('/descargar_archivo/<path:nombre_archivo>')
def descargar_archivo(nombre_archivo):
    # Validación de seguridad: Solo el administrador puede descargar
    if 'usuario' not in session or session.get('rol') != 'supremo':
        return "Acceso denegado: Solo administradores pueden descargar respaldos.", 403

    # Definir la ruta del disco duro de Render
    directorio_datos = '/var/data'

    # Fallback si se está probando en la computadora local (Windows)
    if not os.path.exists(directorio_datos):
        directorio_datos = os.path.dirname(os.path.abspath(__file__))

    try:
        ruta_archivo = os.path.realpath(os.path.join(directorio_datos, nombre_archivo))
        if not ruta_archivo.startswith(os.path.realpath(directorio_datos)):
            return "Acceso denegado: Solo administradores pueden descargar respaldos.", 403
        if not os.path.isfile(ruta_archivo):
            return f"El archivo '{nombre_archivo}' no existe en el servidor.", 404
        return send_from_directory(directorio_datos, nombre_archivo, as_attachment=True)
    except FileNotFoundError:
        return f"El archivo '{nombre_archivo}' no existe en el servidor.", 404

def datos_para_reportes_caidos():
    """Lectura fresca sin recargar ni guardar los objetos financieros globales."""
    if SessionLocal:
        with SessionLocal() as db:
            return ([_registro_modelo_a_dict(r) for r in db.query(DBRegistro).all()],
                    {e.token: {'usuario': e.usuario, 'grupo': e.grupo} for e in db.query(DBEnlace).all()})
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding='utf-8') as archivo:
            datos = json.load(archivo)
        return datos.get('registros', []), datos.get('enlaces_db', {})
    return copy.deepcopy(registros), copy.deepcopy(enlaces_db)


from vistas_reportes_caidos import registrar_reportes_caidos
almacen_reportes_caidos = registrar_reportes_caidos(app, {
    'motor': lambda: engine,
    'archivo': lambda: DATA_FILE,
    'usuario': usuario_actual_fichas,
    'datos': datos_para_reportes_caidos,
})

from reportes_diarios import iniciar_programador
programador_informes_diarios = iniciar_programador(app.config['UPLOAD_FOLDER'])

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
