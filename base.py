"""
La base del módulo de WhatsApp en la nube: la base de datos, el cifrado y los límites.

Qué se guarda aquí y qué no. Este módulo atiende WhatsApp 24 horas y agenda citas; por eso guarda el nombre y el
teléfono de quien escribe, lo que escribió y la cita que se apartó. NADA MÁS: ni diagnósticos, ni motivos de
consulta, ni nada del expediente, que no sale nunca de la computadora del consultorio.

Todo lo personal (nombre, teléfono y texto) se guarda cifrado con la llave del servidor (AES-256-GCM). Lo que
queda en claro son las horas y los estados, que es lo que hace falta para agendar.

El calendario que usa es un ESPEJO: NICO publica cada tanto los huecos libres del consultorio (día, hora y tipo
de cita, sin nombres) y este módulo aparta de ahí. Cuando NICO abre, se baja las citas nuevas y las mete en la
agenda de verdad.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time

# Lote74b: la librería de cifrado se carga UNA vez, al arrancar, antes de que gunicorn abra sus hilos. Cargada a media
# petición, dos peticiones al mismo tiempo (dos pestañas del panel) la dejaban a medias («partially initialized
# module») y el panel daba error 500 hasta reiniciar el servicio.
from cryptography.hazmat.primitives import serialization  # noqa: F401,E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401,E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401,E402

ESQUEMA = """
-- lote42: mensajes cobrados por Meta, por mes (lote72j: informativo; ya no se bonifican en la licencia)
CREATE TABLE IF NOT EXISTS wa_uso (
    numero_id    TEXT NOT NULL,
    mes          TEXT NOT NULL,                     -- '2026-11'
    plantillas   INTEGER NOT NULL DEFAULT 0,
    bonificado   REAL,                              -- cuándo se descontó del pago de la licencia
    PRIMARY KEY (numero_id, mes)
);
-- lote72g: lo que Meta reporta que le cobró al médico por mes (informativo: lo paga él, aparte)
CREATE TABLE IF NOT EXISTS wa_costo (
    numero_id    TEXT NOT NULL,
    mes          TEXT NOT NULL,
    costo        REAL,                              -- lo que dice Meta (pricing_analytics), en su moneda, sin IVA
    moneda       TEXT,
    mensajes     INTEGER,                           -- mensajes que Meta cuenta en ese costo
    consultado   REAL,                              -- cuándo se le preguntó a Meta
    PRIMARY KEY (numero_id, mes)
);
-- lote72g: cada mensaje que Meta marcó como cobrado, una sola vez (llegan varios acuses por mensaje)
CREATE TABLE IF NOT EXISTS wa_cobrado (
    id_canal     TEXT PRIMARY KEY,
    numero_id    TEXT NOT NULL,
    mes          TEXT NOT NULL,
    categoria    TEXT,
    en           REAL NOT NULL
);
-- lote42: conexiones del WhatsApp del médico con Meta (registro integrado), de un solo uso
CREATE TABLE IF NOT EXISTS wa_conexion (
    ticket_hash  TEXT PRIMARY KEY,
    licencia_id  TEXT NOT NULL,
    creado       REAL NOT NULL,
    vence        REAL NOT NULL,
    estado       TEXT NOT NULL DEFAULT 'PENDIENTE',  -- PENDIENTE | LISTO | ERROR | ENTREGADO
    numero_id    TEXT,
    llave_caja   BLOB,
    nombre       TEXT,
    telefono     TEXT,
    plantilla    TEXT,
    error        TEXT
);
CREATE TABLE IF NOT EXISTS consultorio (
    numero_id          TEXT PRIMARY KEY,
    llave_hash         TEXT NOT NULL,              -- la llave con la que NICO se identifica (solo su huella)
    nombre             TEXT NOT NULL DEFAULT '',   -- cómo se llama el consultorio en los mensajes
    token_caja         BLOB,                       -- el token de WhatsApp del consultorio, cifrado
    plantilla          TEXT NOT NULL DEFAULT '',   -- plantilla aprobada para el recordatorio
    plantilla_idioma   TEXT NOT NULL DEFAULT 'es_MX',
    horas_antes        INTEGER NOT NULL DEFAULT 24,
    ventana_horas      INTEGER NOT NULL DEFAULT 24,
    desfase_min        INTEGER NOT NULL DEFAULT -360,   -- diferencia del consultorio con UTC (lo dice NICO)
    encendido          INTEGER NOT NULL DEFAULT 1,
    personalizacion    TEXT,                       -- qué contesta solo y con qué palabras (lo decide el médico)
    nota               TEXT,
    creado             REAL NOT NULL,
    sincronizado       REAL
);

-- El espejo del calendario: un renglón por hueco que NICO publicó.
CREATE TABLE IF NOT EXISTS hueco (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    numero_id    TEXT NOT NULL,
    fecha        TEXT NOT NULL,                    -- '2026-10-27'
    hora         TEXT NOT NULL,                    -- '09:00'
    tipo         TEXT NOT NULL,
    estado       TEXT NOT NULL DEFAULT 'LIBRE',    -- LIBRE | APARTADO
    publicado    REAL NOT NULL,
    UNIQUE (numero_id, fecha, hora)
);

-- Las citas que apartó este módulo. NICO se las baja y las mete en su agenda.
CREATE TABLE IF NOT EXISTS cita (
    id            TEXT PRIMARY KEY,
    numero_id     TEXT NOT NULL,
    fecha         TEXT NOT NULL,
    hora          TEXT NOT NULL,
    tipo          TEXT NOT NULL,
    nombre_caja   BLOB NOT NULL,
    telefono_caja BLOB NOT NULL,
    estado        TEXT NOT NULL DEFAULT 'APARTADA', -- APARTADA | CONFIRMADA | CANCELADA
    creada        REAL NOT NULL,
    cambiada      REAL NOT NULL,
    bajada        REAL,                              -- cuándo se la llevó NICO
    recordada     REAL                               -- cuándo salió su recordatorio (una sola vez)
);
CREATE INDEX IF NOT EXISTS ix_cita ON cita (numero_id, fecha, hora);

-- La conversación viva de cada teléfono: en qué paso va y si la automatización está pausada.
CREATE TABLE IF NOT EXISTS sesion (
    numero_id     TEXT NOT NULL,
    telefono_hash TEXT NOT NULL,                   -- para buscar sin guardar el teléfono en claro
    telefono_caja BLOB NOT NULL,
    nombre_caja   BLOB,
    paso          TEXT NOT NULL DEFAULT 'NINGUNO',
    ofrecidos     TEXT NOT NULL DEFAULT '[]',      -- los huecos que se le enseñaron, en orden
    escogido      TEXT,                            -- 'fecha|hora|tipo' mientras se pide el nombre
    pausada       INTEGER NOT NULL DEFAULT 0,      -- solo si el médico lo pidió desde NICO («solo contesto yo»)
    por_que       TEXT,                            -- por qué se pausó (lo lee el médico en NICO; no se manda)
    callado_hasta REAL,                            -- lote73f: el médico contestó; el asistente espera hasta aquí
    ultimo_suyo   REAL,
    ultimo_nuestro REAL,
    actualizada   REAL NOT NULL,
    PRIMARY KEY (numero_id, telefono_hash)
);

-- Todo lo que entra y sale, para que NICO lo recoja y el médico lo vea completo.
CREATE TABLE IF NOT EXISTS mensaje (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    numero_id     TEXT NOT NULL,
    telefono_caja BLOB NOT NULL,
    nombre_caja   BLOB,
    texto_caja    BLOB NOT NULL,
    direccion     TEXT NOT NULL,                   -- ENTRA | SALE
    id_canal      TEXT,
    cita_id       TEXT,
    en            REAL NOT NULL,
    por_que       TEXT                             -- lote73f: por qué el asistente no contestó (para el médico)
);
CREATE INDEX IF NOT EXISTS ix_mensaje ON mensaje (numero_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS ix_mensaje_canal ON mensaje (numero_id, id_canal) WHERE id_canal IS NOT NULL;

CREATE TABLE IF NOT EXISTS limite (
    clave    TEXT NOT NULL,
    ventana  INTEGER NOT NULL,
    cuenta   INTEGER NOT NULL,
    PRIMARY KEY (clave, ventana)
);
"""


def _diario_pedido() -> str:
    """WAL por omisión; en el disco de Render va DELETE (SERVICIO_DIARIO), que no usa memoria compartida entre
    archivos y no dejó «disk I/O error» (lote42b). Un solo proceso: WAL no hace falta ahí."""
    diario = os.environ.get("SERVICIO_DIARIO", "WAL").strip().upper()
    return diario if diario in ("WAL", "DELETE", "TRUNCATE") else "WAL"


def _aviso(texto: str) -> None:
    """Lote 72b: lo que pasa con la base al arrancar queda en el registro de Render."""
    print(f"[servicio] {texto}", flush=True)


class ErrorServicio(Exception):
    def __init__(self, estado: int, codigo: str, mensaje: str, **extra):
        super().__init__(mensaje)
        self.estado, self.codigo, self.mensaje, self.extra = estado, codigo, mensaje, extra


class Deposito:
    """La base de datos del servicio, con su llave. Una instancia por aplicación."""

    def __init__(self, ruta: str, llave_hex: str, horas_guardadas: int = 24 * 90):
        llave_hex = (llave_hex or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", llave_hex):
            llave = bytes.fromhex(llave_hex)
        elif len(llave_hex) >= 32:
            # La que genera Render (base64 de 32 bytes al azar) u otra larga: se usa su huella SHA-256 como llave.
            llave = hashlib.sha256(llave_hex.encode("utf-8")).digest()
        else:
            raise RuntimeError("Falta SERVICIO_LLAVE: al menos 32 caracteres al azar (o 64 hexadecimales). Ver LEEME.md.")
        self.ruta = ruta
        self.horas_guardadas = horas_guardadas
        self._cajas = hmac.new(llave, b"cajas-v1", hashlib.sha256).digest()
        self._llaves = hmac.new(llave, b"llaves-v1", hashlib.sha256).digest()
        self._diario = _diario_pedido()
        self._poner_diario()
        con = self.conexion()
        try:
            con.executescript(ESQUEMA)
            # una base de antes de la personalización: se le agrega la columna (no se pierde nada)
            columnas = {f[1] for f in con.execute("PRAGMA table_info(consultorio)")}
            if "personalizacion" not in columnas:
                con.execute("ALTER TABLE consultorio ADD COLUMN personalizacion TEXT")
            # lote42: el número conectado por el médico desde NICO (registro integrado de Meta)
            for col, tipo in (("licencia_id", "TEXT"), ("paga", "TEXT NOT NULL DEFAULT 'GMTO'"),
                              ("waba_id", "TEXT"), ("pin_caja", "BLOB"),
                              ("app_negocio", "INTEGER NOT NULL DEFAULT 0"),    # lote68: coexistencia
                              # lote72f: el cobro de Meta en la cuenta del médico
                              ("sin_pago", "REAL"),            # cuándo Meta dijo que no pudo cobrar (131042)
                              ("tarjeta", "INTEGER"),          # 1 tiene método de pago, 0 no, vacío: no se sabe
                              ("tarjeta_revisada", "REAL")):
                if col not in columnas:
                    con.execute(f"ALTER TABLE consultorio ADD COLUMN {col} {tipo}")
            # lote73f: el asistente ya no se queda callado para siempre (ver cerebro.py)
            if "callado_hasta" not in {f[1] for f in con.execute("PRAGMA table_info(sesion)")}:
                con.execute("ALTER TABLE sesion ADD COLUMN callado_hasta REAL")
            if "por_que" not in {f[1] for f in con.execute("PRAGMA table_info(mensaje)")}:
                con.execute("ALTER TABLE mensaje ADD COLUMN por_que TEXT")
        finally:
            con.close()

    # ----- base
    def conexion(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.ruta, timeout=10, isolation_level=None)
        con.row_factory = sqlite3.Row
        # Lote 72b: el modo del diario ya NO se pone en cada conexión. Cambiarlo pide escribir en la base, y
        # cuando otro proceso la tenía tomada (la instancia anterior de Render, mientras termina de apagarse)
        # TODO fallaba con «database is locked», hasta la revisión de salud, y el deploy se atoraba 15 minutos.
        # WAL se queda guardado en el archivo y DELETE es lo que SQLite usa siempre; solo TRUNCATE va aquí.
        if self._diario == "TRUNCATE":
            con.execute("PRAGMA journal_mode = TRUNCATE")
        return con

    def _poner_diario(self, intentos: int = 6, espera: float = 5.0) -> None:
        """Una sola vez, al arrancar: el modo del diario. Si la base está tomada por otro proceso, lo dice en el
        registro y vuelve a intentar; si no se puede, arranca igual (lo que solo lee sigue funcionando)."""
        if os.path.exists(self.ruta + "-journal"):
            _aviso("hay un diario pendiente de otro arranque (gmto.db-journal); SQLite lo recupera al escribir")
        for intento in range(1, intentos + 1):
            con = sqlite3.connect(self.ruta, timeout=10, isolation_level=None)
            try:
                actual = con.execute(f"PRAGMA journal_mode = {self._diario}").fetchone()[0]
                _aviso(f"base abierta (diario {str(actual).upper()})")
                return
            except sqlite3.OperationalError as exc:
                _aviso(f"la base está ocupada por otro proceso ({exc}); intento {intento} de {intentos}")
            finally:
                con.close()
            time.sleep(espera)
        _aviso("no se pudo poner el modo del diario; se arranca igual y se reintenta al escribir")

    # ----- cifrado
    def cifrar(self, texto: str, aad: str) -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(self._cajas).encrypt(nonce, (texto or "").encode("utf-8"), aad.encode("utf-8"))

    def abrir(self, caja, aad: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if caja is None:
            return ""
        crudo = bytes(caja)
        return AESGCM(self._cajas).decrypt(crudo[:12], crudo[12:], aad.encode("utf-8")).decode("utf-8")

    def huella(self, valor: str) -> str:
        return hmac.new(self._llaves, (valor or "").encode("utf-8"), hashlib.sha256).hexdigest()

    def publico(self, *partes) -> str:
        return hmac.new(self._llaves, "|".join(str(p) for p in partes).encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]

    # ----- límites y limpieza
    def contar(self, clave: str, maximo: int, segundos: int) -> None:
        ventana = int(time.time() // segundos)
        con = self.conexion()
        try:
            con.execute("INSERT INTO limite (clave, ventana, cuenta) VALUES (?, ?, 1) "
                        "ON CONFLICT (clave, ventana) DO UPDATE SET cuenta = cuenta + 1", (clave, ventana))
            n = con.execute("SELECT cuenta FROM limite WHERE clave=? AND ventana=?", (clave, ventana)).fetchone()[0]
        except sqlite3.OperationalError as exc:
            # Lote 72b: con la base tomada un momento, no se cuenta esta petición en vez de tumbarla con un 500.
            _aviso(f"no se pudo contar una petición: {exc}")
            return
        finally:
            con.close()
        if n > maximo:
            raise ErrorServicio(429, "limite", "Demasiadas solicitudes. Intenta más tarde.")

    def limpiar(self) -> None:
        """Lo viejo se borra solo: los mensajes y las citas que ya pasaron, y las sesiones muertas."""
        limite = time.time() - self.horas_guardadas * 3600
        con = self.conexion()
        try:
            con.execute("DELETE FROM mensaje WHERE en < ?", (limite,))
            con.execute("DELETE FROM cita WHERE cambiada < ? AND bajada IS NOT NULL", (limite,))
            con.execute("DELETE FROM sesion WHERE actualizada < ?", (time.time() - 30 * 24 * 3600,))
            con.execute("DELETE FROM limite WHERE ventana < ?", (int(time.time() // 3600) - 48,))
            con.execute("DELETE FROM hueco WHERE fecha < ?", (time.strftime("%Y-%m-%d"),))
        finally:
            con.close()


def ahora() -> float:
    return time.time()


def json_seguro(texto, omision):
    try:
        return json.loads(texto)
    except (TypeError, ValueError):
        return omision


def solo_digitos(valor) -> str:
    return re.sub(r"\D", "", str(valor or ""))


def telefono_e164(valor) -> str:
    """'523311112222' -> '+523311112222'. Lo que no tenga de 8 a 15 dígitos no es un teléfono."""
    digitos = solo_digitos(valor)
    if digitos.startswith("521") and len(digitos) == 13:        # México manda a veces el 1 de más
        digitos = "52" + digitos[3:]
    return f"+{digitos}" if 8 <= len(digitos) <= 15 else ""


def nuevo_id() -> str:
    return secrets.token_hex(16)


# --------------------------------------------------------------------------- lote72f: lo que cobra Meta
def contar_plantilla(con: sqlite3.Connection, numero_id: str) -> None:
    """Cada plantilla que sale (recordatorio o enlace de videoconsulta) es lo que cobra Meta; se cuenta por mes
    para regresársela al médico en su licencia (lote42)."""
    from datetime import datetime, timezone
    con.execute("INSERT INTO wa_uso (numero_id, mes, plantillas) VALUES (?,?,1) ON CONFLICT (numero_id, mes) "
                "DO UPDATE SET plantillas=plantillas+1",
                (numero_id, datetime.now(timezone.utc).strftime("%Y-%m")))


def anotar_pago(con: sqlite3.Connection, numero_id: str, bien: bool) -> None:
    """Lote72f: Meta dijo que no pudo cobrar (bien=False) o cobró un mensaje sin problema (bien=True)."""
    if bien:
        con.execute("UPDATE consultorio SET sin_pago=NULL, tarjeta=1, tarjeta_revisada=? WHERE numero_id=? AND "
                    "(sin_pago IS NOT NULL OR tarjeta IS NULL OR tarjeta<>1)", (ahora(), numero_id))
    else:
        con.execute("UPDATE consultorio SET sin_pago=COALESCE(sin_pago, ?) WHERE numero_id=?", (ahora(), numero_id))
