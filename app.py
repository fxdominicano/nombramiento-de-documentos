"""Extractor y Recuperador de Pólizas de Seguros con IA y Sincronización en Drive.

Módulo principal de Streamlit que gestiona la extracción estructurada de datos
de pólizas mediante Gemini, la sincronización del historial en Google Drive y la
recuperación inmediata sin consumo de IA para documentos previamente nombrados.
"""

from abc import ABC, abstractmethod
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
import re
import time
from typing import Any, TypedDict
import zipfile

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaInMemoryUpload, MediaIoBaseDownload
import google.generativeai as genai
from pydantic import BaseModel, ConfigDict, Field, ValidationError
import streamlit as st

try:
    import structlog

    TIENE_STRUCTLOG = True
except ImportError:
    TIENE_STRUCTLOG = False

try:
    import sentry_sdk

    TIENE_SENTRY = True
except ImportError:
    TIENE_SENTRY = False

# ==============================================================================
# 1. CONFIGURACIÓN DE PÁGINA (DEBE SER EL PRIMER COMANDO DE STREAMLIT)
# ==============================================================================
st.set_page_config(
    page_title="Extractor de Seguros IA", page_icon="🌐", layout="centered"
)


# ==============================================================================
# 2. CONFIGURACIÓN DE OBSERVABILIDAD ADAPTATIVA (STRUCTLOG / JSON NATIVO)
# ==============================================================================
class LoggerJSONNativo:
    """Logger estructurado en JSON usando la biblioteca estándar de Python."""

    def __init__(self, nombre: str) -> None:
        self._logger = logging.getLogger(nombre)
        if not self._logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._logger.addHandler(handler)
            self._logger.setLevel(logging.INFO)

    def _emitir(self, nivel: str, evento: str, **kwargs: Any) -> None:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": nivel,
            "event": evento,
            **kwargs,
        }
        mensaje = json.dumps(payload, ensure_ascii=False, default=str)
        getattr(self._logger, nivel)(mensaje)

    def info(self, evento: str, **kwargs: Any) -> None:
        self._emitir("info", evento, **kwargs)

    def warning(self, evento: str, **kwargs: Any) -> None:
        self._emitir("warning", evento, **kwargs)

    def error(self, evento: str, **kwargs: Any) -> None:
        self._emitir("error", evento, **kwargs)


if TIENE_STRUCTLOG:
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=True,
    )
    logger: Any = structlog.get_logger(__name__)
else:
    logger = LoggerJSONNativo(__name__)


def obtener_secreto_seguro(clave: str) -> Any:
    """Lee un secreto de Streamlit o variable de entorno sin lanzar excepción."""
    try:
        if clave in st.secrets:
            return st.secrets[clave]
    except Exception:
        pass
    return os.getenv(clave)


def capturar_excepcion_monitoreo(exc: Exception) -> None:
    """Envía excepciones a Sentry si el SDK está instalado y configurado."""
    if TIENE_SENTRY:
        sentry_sdk.capture_exception(exc)


sentry_dsn = obtener_secreto_seguro("SENTRY_DSN")
if TIENE_SENTRY and sentry_dsn:
    sentry_sdk.init(dsn=str(sentry_dsn), traces_sample_rate=0.2)

st.title("🌐 Extractor de Seguros - Nube Sincronizada")
st.markdown(
    "Procesamiento de pólizas con protección de consumo, recuperación por olvido, "
    "edición en pantalla y registro en Google Drive."
)

# ==============================================================================
# 3. CONFIGURACIÓN DE SEGURIDAD Y LLAVES
# ==============================================================================
gemini_api_key = obtener_secreto_seguro("GEMINI_API_KEY")
gcp_service_account = obtener_secreto_seguro("GCP_SERVICE_ACCOUNT")

if gemini_api_key and gcp_service_account:
    genai.configure(api_key=str(gemini_api_key))
else:
    st.error(
        "🔑 Falta configurar 'GEMINI_API_KEY' o 'GCP_SERVICE_ACCOUNT' en los secretos de Streamlit."
    )
    st.stop()

# Inicializar memorias de la sesión actual
if "archivos_listos" not in st.session_state:
    st.session_state.archivos_listos = {}

if "archivos_con_error" not in st.session_state:
    st.session_state.archivos_con_error = {}

if "metadatos_lote" not in st.session_state:
    st.session_state.metadatos_lote = {}

if "log_drive_cache" not in st.session_state:
    st.session_state.log_drive_cache = None

if "toast_pendiente" not in st.session_state:
    st.session_state.toast_pendiente = None

# Mostrar notificación diferida tras un st.rerun()
if st.session_state.toast_pendiente:
    st.toast(st.session_state.toast_pendiente, icon="✅")
    st.session_state.toast_pendiente = None

# ID DIRECTO DEL ARCHIVO EN DRIVE (registro_procesados)
FILE_ID = "1qC9450pvpyFgTOc6uyDegSmdVjWmT4qM"


# ==============================================================================
# 4. MODELOS DE DATOS (PYDANTIC V2 & TYPEDDICT PARA STRUCTURED OUTPUT)
# ==============================================================================
class EsquemaPoliza(TypedDict):
    """Esquema nativo para Structured Output de Google Generative AI."""

    nombres: str
    apellidos: str
    tipo_documento: str
    concepto: str
    numero_poliza: str
    fecha_inicio: str
    fecha_fin: str


class DatosPolizaIA(BaseModel):
    """Modelo Pydantic V2 para validar y sanitizar la salida JSON de Gemini."""

    nombres: str = Field(default="")
    apellidos: str = Field(default="")
    tipo_documento: str = Field(default="")
    concepto: str = Field(default="")
    numero_poliza: str = Field(default="")
    fecha_inicio: str = Field(default="")
    fecha_fin: str = Field(default="")


class RegistroHistoricoDrive(BaseModel):
    """Representa una póliza previamente nombrada y almacenada en Drive."""

    model_config = ConfigDict(extra="ignore")

    nombre_original: str = Field(default="")
    nombre_nuevo: str = Field(default="")
    fecha_revision: str = Field(default="")


class EventoActividad(BaseModel):
    """Representa un evento dentro de la bitácora de auditoría en Drive."""

    model_config = ConfigDict(extra="ignore")

    fecha: str = Field(default="")
    archivo: str = Field(default="")
    estado: str = Field(default="")
    detalle: str = Field(default="")


class LogDrive(BaseModel):
    """Estructura raíz validada del archivo JSON de control en Google Drive."""

    model_config = ConfigDict(extra="ignore")

    procesados: dict[str, RegistroHistoricoDrive] = Field(default_factory=dict)
    actividad_reciente: list[EventoActividad] = Field(default_factory=list)


class DocumentoEntrada(BaseModel):
    """Encapsula un archivo cargado en memoria junto a su huella SHA-256."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    nombre_original: str
    contenido_bytes: bytes
    extension: str
    hash_sha256: str


class ResultadoResolucion(BaseModel):
    """Resultado estandarizado tras resolver un documento (vía caché o IA)."""

    nombre_nuevo: str
    es_manual: bool
    recuperado_de_cache: bool
    cliente: str
    concepto: str
    numero_poliza: str
    fecha_inicio: str
    fecha_fin: str


# ==============================================================================
# 5. REPOSITORIO GOOGLE DRIVE Y UTILIDADES DE FORMATEO
# ==============================================================================
def obtener_mime_por_extension(extension: str) -> str:
    """Retorna el MIME type estándar correspondiente a la extensión del archivo."""
    ext = extension.lower().strip()
    if ext == ".pdf":
        return "application/pdf"
    if ext == ".png":
        return "image/png"
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    return "application/octet-stream"


def obtener_servicio_drive() -> Any:
    """Construye y retorna el cliente autenticado de Google Drive API v3.

    Returns:
        Resource: Instancia del servicio de Google Drive v3.
    """
    secreto_gcp = obtener_secreto_seguro("GCP_SERVICE_ACCOUNT")
    info_claves = (
        json.loads(secreto_gcp)
        if isinstance(secreto_gcp, str)
        else dict(secreto_gcp)
    )

    if "private_key" in info_claves:
        info_claves["private_key"] = info_claves["private_key"].replace(
            "\\n", "\n"
        )

    credenciales = service_account.Credentials.from_service_account_info(
        info_claves, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=credenciales, cache_discovery=False)


def cargar_log_desde_drive(forzar_recarga: bool = False) -> LogDrive:
    """Descarga y valida con Pydantic V2 el historial JSON desde Google Drive.

    Args:
        forzar_recarga: Si es True, ignora la caché de sesión y consulta Drive.

    Returns:
        LogDrive: Objeto validado con el diccionario de procesados y actividad.
    """
    if not forzar_recarga and st.session_state.log_drive_cache is not None:
        return st.session_state.log_drive_cache

    log_vacio = LogDrive()
    try:
        drive_service = obtener_servicio_drive()

        try:
            peticion = drive_service.files().get_media(fileId=FILE_ID)
            with io.BytesIO() as fh:
                descargador = MediaIoBaseDownload(fh, peticion)
                done = False
                while not done:
                    _, done = descargador.next_chunk()
                contenido = fh.getvalue().decode("utf-8").strip()

        except HttpError as e_binario:
            if "fileNotDownloadable" not in str(e_binario):
                logger.error("drive_api_error", error=str(e_binario))
                st.error(f"❌ Error de acceso a la API de Drive: {e_binario}")
                return log_vacio

            metadatos = (
                drive_service.files()
                .get(fileId=FILE_ID, fields="mimeType")
                .execute()
            )
            mime_type = metadatos.get("mimeType", "")
            export_mime = (
                "text/csv" if "spreadsheet" in mime_type else "text/plain"
            )
            peticion = drive_service.files().export_media(
                fileId=FILE_ID, mimeType=export_mime
            )

            with io.BytesIO() as fh:
                descargador = MediaIoBaseDownload(fh, peticion)
                done = False
                while not done:
                    _, done = descargador.next_chunk()
                contenido = fh.getvalue().decode("utf-8").strip()

        if not contenido:
            st.session_state.log_drive_cache = log_vacio
            return log_vacio

        datos_crudos = json.loads(contenido)
        if not isinstance(datos_crudos, dict):
            raise ValueError("La raíz del JSON en Drive no es un objeto válido.")

        if "procesados" not in datos_crudos:
            datos_crudos = {
                "procesados": datos_crudos,
                "actividad_reciente": [],
            }

        log_validado = LogDrive.model_validate(datos_crudos)
        st.session_state.log_drive_cache = log_validado
        return log_validado

    except (json.JSONDecodeError, ValidationError, ValueError) as e_val:
        logger.warning("drive_json_validation_error", error=str(e_val))
        st.warning(
            "⚠️ Formato JSON inválido detectado en la nube. Reestructurando historial..."
        )
        return log_vacio
    except Exception as e:
        capturar_excepcion_monitoreo(e)
        logger.error("drive_unexpected_error", error=str(e))
        st.error(f"❌ Error general al procesar el historial: {e}")
        return log_vacio


def guardar_log_en_drive(log_actualizado: LogDrive) -> None:
    """Serializa y actualiza el archivo JSON de control en Google Drive.

    Args:
        log_actualizado: Instancia validada de LogDrive a persistir.
    """
    payload_dict = log_actualizado.model_dump()
    contenido_json = json.dumps(
        payload_dict, ensure_ascii=False, indent=4
    ).encode("utf-8")

    for intento_drive in range(2):
        try:
            drive_service = obtener_servicio_drive()
            media = MediaInMemoryUpload(
                contenido_json, mimetype="application/json", resumable=True
            )
            drive_service.files().update(
                fileId=FILE_ID, media_body=media
            ).execute()
            st.session_state.log_drive_cache = log_actualizado
            logger.info(
                "drive_log_updated",
                total_procesados=len(log_actualizado.procesados),
            )
            return
        except Exception as e:
            if intento_drive == 0:
                time.sleep(2)
            else:
                capturar_excepcion_monitoreo(e)
                logger.error("drive_save_failed", error=str(e))
                st.error(
                    f"❌ Error al actualizar el historial en Google Drive: {e}"
                )


def corregir_formato_fecha(fecha_str: str) -> str:
    """Normaliza fechas al formato DD-MM-AAAA para nombres de archivo.

    Args:
        fecha_str: Cadena de fecha extraída por IA o ingresada manualmente.

    Returns:
        str: Fecha formateada como DD-MM-AAAA o la cadena original si no aplica.
    """
    if not fecha_str or "especificado" in str(fecha_str).lower():
        return fecha_str
    limpia = re.sub(r"[-/.\s]", "-", str(fecha_str).strip())
    partes = limpia.split("-")
    if len(partes) >= 3:
        dia = partes[0].strip().zfill(2)
        mes = partes[1].strip().zfill(2)
        anio = partes[2].strip()
        if len(anio) == 2:
            anio = "20" + anio
        return f"{dia}-{mes}-{anio}"
    return fecha_str


def construir_nombre_estandar(
    cliente: str,
    concepto: str,
    numero_poliza: str,
    fecha_inicio: str,
    fecha_fin: str,
    extension: str,
) -> str:
    """Construye el nombre estandarizado en mayúsculas según regla corporativa.

    Args:
        cliente: Nombre completo o razón social del asegurado.
        concepto: Tipo de movimiento o ramo de la póliza.
        numero_poliza: Identificador alfanumérico de la póliza.
        fecha_inicio: Fecha de inicio de vigencia.
        fecha_fin: Fecha de vencimiento de vigencia.
        extension: Extensión original del archivo (ej. '.pdf').

    Returns:
        str: Nombre de archivo normalizado en mayúsculas.
    """
    f_inicio = corregir_formato_fecha(fecha_inicio)
    f_fin = corregir_formato_fecha(fecha_fin)
    tipo_doc = concepto.strip() if concepto.strip() else "DOCUMENTO"
    cliente_limpio = cliente.strip()
    poliza_limpia = numero_poliza.strip()

    cadena_nombre = (
        f"{cliente_limpio} - PÓLIZA - {tipo_doc} - {poliza_limpia} "
        f"- VIGENCIA {f_inicio} AL {f_fin}{extension}"
    )
    return re.sub(r"\s+", " ", cadena_nombre).upper()


def desglosar_nombre_estructurado(
    nombre_estructurado: str, extension: str
) -> dict[str, str]:
    """Extrae los campos individuales desde un nombre ya estandarizado.

    Args:
        nombre_estructurado: Nombre previamente generado y guardado en Drive.
        extension: Extensión del archivo (ej. '.pdf').

    Returns:
        dict[str, str]: Diccionario con cliente, concepto, numero_poliza y fechas.
    """
    base = nombre_estructurado
    if extension and base.lower().endswith(extension.lower()):
        base = base[: -len(extension)]

    patron = (
        r"^(.*?)\s*-\s*PÓLIZA\s*-\s*(.*?)\s*-\s*(.*?)\s*-\s*VIGENCIA\s*(.*?)\s*AL\s*(.*)$"
    )
    coincidencia = re.match(patron, base, re.IGNORECASE)
    if coincidencia:
        return {
            "cliente": coincidencia.group(1).strip(),
            "concepto": coincidencia.group(2).strip(),
            "numero_poliza": coincidencia.group(3).strip(),
            "fecha_inicio": coincidencia.group(4).strip(),
            "fecha_fin": coincidencia.group(5).strip(),
        }
    return {
        "cliente": "",
        "concepto": "",
        "numero_poliza": "",
        "fecha_inicio": "",
        "fecha_fin": "",
    }


def limpiar_respuesta_json(texto_respuesta: str) -> str:
    """Elimina delimitadores Markdown ```json si estuvieran presentes."""
    texto = texto_respuesta.strip()
    if texto.startswith("```"):
        texto = re.sub(r"^```(?:json)?\s*", "", texto)
        texto = re.sub(r"\s*```$", "", texto)
    return texto.strip()


def construir_zip_en_memoria(archivos_dict: dict[str, bytes]) -> bytes:
    """Empaqueta un diccionario {nombre_archivo: bytes} en un archivo .ZIP.

    Args:
        archivos_dict: Mapa de nombres de archivo destino a su contenido binario.

    Returns:
        bytes: Contenido binario del archivo ZIP resultante.
    """
    with io.BytesIO() as zip_buffer:
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for nombre_archivo, contenido_bytes in archivos_dict.items():
                zip_file.writestr(nombre_archivo, contenido_bytes)
        return zip_buffer.getvalue()


def registrar_documento_en_sesion(
    doc: DocumentoEntrada, resultado: ResultadoResolucion
) -> None:
    """Sincroniza un documento resuelto en las estructuras de estado de Streamlit.

    Args:
        doc: Documento de entrada con bytes y hash.
        resultado: Metadatos resueltos (desde caché de Drive o desde IA).
    """
    clave_error = f"[ERROR] - {doc.nombre_original}".upper()
    st.session_state.archivos_listos.pop(clave_error, None)
    st.session_state.archivos_con_error.pop(clave_error, None)
    st.session_state.archivos_listos[resultado.nombre_nuevo] = (
        doc.contenido_bytes
    )

    st.session_state.metadatos_lote[doc.hash_sha256] = {
        "hash": doc.hash_sha256,
        "nombre_original": doc.nombre_original,
        "nombre_actual": resultado.nombre_nuevo,
        "extension": doc.extension,
        "bytes": doc.contenido_bytes,
        "es_manual": resultado.es_manual,
        "cliente": resultado.cliente,
        "concepto": resultado.concepto,
        "numero_poliza": resultado.numero_poliza,
        "fecha_inicio": resultado.fecha_inicio,
        "fecha_fin": resultado.fecha_fin,
    }


# ==============================================================================
# 6. ARQUITECTURA STRATEGY PATTERN (RECUPERACIÓN VS. EXTRACCIÓN IA)
# ==============================================================================
config_generacion = {
    "response_mime_type": "application/json",
    "response_schema": EsquemaPoliza,
    "temperature": 0.1,
}

modelo_principal = genai.GenerativeModel(
    model_name="gemini-3.8-flash",
    generation_config=config_generacion,
)

modelo_respaldo = genai.GenerativeModel(
    model_name="gemini-3.7-flash",
    generation_config=config_generacion,
)


class EstrategiaResolucionDocumento(ABC):
    """Interfaz base (SOLID - OCP/DIP) para estrategias de nombrado."""

    @abstractmethod
    def resolver(
        self, doc: DocumentoEntrada, log_drive: LogDrive
    ) -> ResultadoResolucion:
        """Resuelve el nombre estandarizado y metadatos de un documento."""


class EstrategiaRecuperacionHistorica(EstrategiaResolucionDocumento):
    """Recupera instantáneamente documentos ya nombrados desde el log de Drive."""

    def resolver(
        self, doc: DocumentoEntrada, log_drive: LogDrive
    ) -> ResultadoResolucion:
        """Consulta el registro histórico por SHA-256 sin consumir IA.

        Args:
            doc: Documento de entrada cargado por el usuario.
            log_drive: Historial sincronizado desde Google Drive.

        Returns:
            ResultadoResolucion: Metadatos reconstruidos desde el registro histórico.
        """
        registro = log_drive.procesados[doc.hash_sha256]
        nombre_recuperado = registro.nombre_nuevo
        campos_previos = desglosar_nombre_estructurado(
            nombre_recuperado, doc.extension
        )
        logger.info(
            "documento_recuperado_cache",
            archivo=doc.nombre_original,
            hash=doc.hash_sha256[:12],
            nombre_recuperado=nombre_recuperado,
        )
        return ResultadoResolucion(
            nombre_nuevo=nombre_recuperado,
            es_manual=nombre_recuperado.startswith("[MANUAL]"),
            recuperado_de_cache=True,
            cliente=campos_previos["cliente"],
            concepto=campos_previos["concepto"],
            numero_poliza=campos_previos["numero_poliza"],
            fecha_inicio=campos_previos["fecha_inicio"],
            fecha_fin=campos_previos["fecha_fin"],
        )


class EstrategiaExtraccionGeminiIA(EstrategiaResolucionDocumento):
    """Extrae metadatos de pólizas inéditas mediante Gemini 3.8 / 3.7 Flash."""

    PROMPT_EXTRACCION = (
        "Analiza minuciosamente el documento de seguro y extrae los datos requeridos.\n"
        "- Si el asegurado es una PERSONA JURÍDICA / EMPRESA (ej. 'FARMACIA PUJOLS SRL'), coloca la razón social completa en 'nombres' y deja 'apellidos' como cadena vacía ('').\n"
        "- Extrae el concepto/tipo de movimiento (ej. 'Factura Ajuste', 'Renovación', 'Inclusión', 'Póliza Nueva', 'Incendio y Líneas Aliadas').\n"
        "- Extrae el número de póliza exacto.\n"
        "- VIGENCIAS: Extrae la vigencia del movimiento o factura actual (ej. '13/05/2026' a '31/05/2026'). No utilices vigencias anuales históricas de páginas secundarias si difieren de la principal.\n"
        "- Si algún dato no se encuentra en el documento, devuelve una cadena vacía ('') en ese campo, pero NUNCA omitas las claves del JSON."
    )

    def __init__(
        self, status_placeholder: Any | None = None, etiqueta: str = ""
    ) -> None:
        self.status_placeholder = status_placeholder
        self.etiqueta = etiqueta

    def resolver(
        self, doc: DocumentoEntrada, log_drive: LogDrive
    ) -> ResultadoResolucion:
        """Ejecuta inferencia multimodal con reintentos y validación Pydantic V2.

        Args:
            doc: Documento inédito a analizar.
            log_drive: Historial actual (no utilizado para inferencia directa).

        Returns:
            ResultadoResolucion: Datos extraídos y validados de la póliza.
        """
        mime_type = obtener_mime_por_extension(doc.extension)
        if mime_type == "application/octet-stream":
            mime_type = "image/jpeg"

        intentos_maximos = 3
        tiempos_espera = [8, 15]
        respuesta: Any = None

        for intento in range(intentos_maximos):
            try:
                modelo_actual = (
                    modelo_principal if intento < 2 else modelo_respaldo
                )
                nombre_modelo = (
                    "3.8-Flash" if intento < 2 else "3.7-Flash (Respaldo)"
                )
                timeout_actual = 120.0 if intento == 0 else 180.0

                if self.status_placeholder is not None:
                    self.status_placeholder.text(
                        f"{self.etiqueta} [Intento {intento + 1} - {nombre_modelo}]"
                    )

                respuesta = modelo_actual.generate_content(
                    [
                        {"mime_type": mime_type, "data": doc.contenido_bytes},
                        self.PROMPT_EXTRACCION,
                    ],
                    request_options={"timeout": timeout_actual},
                )
                if respuesta and getattr(respuesta, "text", None):
                    break
            except Exception as e_ia:
                logger.warning(
                    "gemini_retry",
                    archivo=doc.nombre_original,
                    intento=intento + 1,
                    error=str(e_ia),
                )
                if intento < intentos_maximos - 1:
                    espera = tiempos_espera[intento]
                    st.warning(
                        f"⚠️ Reintento {intento + 1} para '{doc.nombre_original}' "
                        f"tras pausa de {espera}s por respuesta tardía o cuota de API..."
                    )
                    time.sleep(espera)
                else:
                    raise e_ia

        if respuesta is None or not getattr(respuesta, "text", None):
            raise RuntimeError(
                "El modelo de IA devolvió una respuesta vacía tras agotar los reintentos."
            )

        texto_limpio = limpiar_respuesta_json(str(respuesta.text))
        datos_validados = DatosPolizaIA.model_validate_json(texto_limpio)

        nombres = datos_validados.nombres.strip()
        apellidos = datos_validados.apellidos.strip()
        concepto = datos_validados.concepto.strip()
        numero_poliza = datos_validados.numero_poliza.strip()
        fecha_inicio = datos_validados.fecha_inicio.strip()
        fecha_fin = datos_validados.fecha_fin.strip()

        nombre_completo = f"{nombres} {apellidos}".strip()
        es_manual = (
            "especificado" in nombres.lower()
            or "especificado" in numero_poliza.lower()
            or (not nombres and not apellidos)
        )

        if es_manual:
            nuevo_nombre = f"[MANUAL] - {doc.nombre_original}".upper()
        else:
            nuevo_nombre = construir_nombre_estandar(
                cliente=nombre_completo,
                concepto=concepto,
                numero_poliza=numero_poliza,
                fecha_inicio=fecha_inicio,
                fecha_fin=fecha_fin,
                extension=doc.extension,
            )

        return ResultadoResolucion(
            nombre_nuevo=nuevo_nombre,
            es_manual=es_manual,
            recuperado_de_cache=False,
            cliente=nombre_completo.upper(),
            concepto=(concepto if concepto else "DOCUMENTO").upper(),
            numero_poliza=numero_poliza.upper(),
            fecha_inicio=corregir_formato_fecha(fecha_inicio),
            fecha_fin=corregir_formato_fecha(fecha_fin),
        )


def preparar_documentos_entrada(
    archivos_streamlit: list[Any],
) -> list[DocumentoEntrada]:
    """Convierte los archivos subidos en Streamlit en modelos DocumentoEntrada."""
    documentos: list[DocumentoEntrada] = []
    for archivo in archivos_streamlit:
        archivo.seek(0)
        contenido = archivo.read()
        extension = os.path.splitext(archivo.name)[1].lower()
        hash_sha256 = hashlib.sha256(contenido).hexdigest()
        documentos.append(
            DocumentoEntrada(
                nombre_original=archivo.name,
                contenido_bytes=contenido,
                extension=extension,
                hash_sha256=hash_sha256,
            )
        )
    return documentos


def procesar_lote_documentos(
    lista_documentos: list[DocumentoEntrada], es_reintento: bool = False
) -> LogDrive:
    """Orquesta el procesamiento de un lote combinando caché de Drive e IA.

    Args:
        lista_documentos: Lista de DocumentoEntrada a procesar.
        es_reintento: Indica si proviene del panel de reintento de errores.

    Returns:
        LogDrive: Estado actualizado del historial tras procesar el lote.
    """
    progreso = st.progress(0)
    status_text = st.empty()

    status_text.text("🔄 Sincronizando historial de seguridad desde Drive...")
    log_actual = cargar_log_desde_drive(forzar_recarga=True)
    total_docs = len(lista_documentos)
    estrategia_cache = EstrategiaRecuperacionHistorica()
    errores_lote: list[Exception] = []

    for index, doc in enumerate(lista_documentos):
        clave_error = f"[ERROR] - {doc.nombre_original}".upper()
        fecha_hora_accion = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

        try:
            if doc.hash_sha256 in log_actual.procesados:
                resultado = estrategia_cache.resolver(doc, log_actual)
                st.info(
                    f"ℹ️ Omitiendo IA para '{doc.nombre_original}'. Recuperado del registro histórico."
                )
                registrar_documento_en_sesion(doc, resultado)
                progreso.progress((index + 1) / total_docs)
                continue

            etiqueta_modo = "Reintentando" if es_reintento else "Analizando"
            etiqueta_estado = (
                f"{etiqueta_modo} póliza ({index + 1}/{total_docs}): {doc.nombre_original}"
            )
            estrategia_ia = EstrategiaExtraccionGeminiIA(
                status_placeholder=status_text, etiqueta=etiqueta_estado
            )
            resultado = estrategia_ia.resolver(doc, log_actual)
            registrar_documento_en_sesion(doc, resultado)

            log_actual.procesados[doc.hash_sha256] = RegistroHistoricoDrive(
                nombre_original=doc.nombre_original,
                nombre_nuevo=resultado.nombre_nuevo,
                fecha_revision=fecha_hora_accion.split()[0],
            )
            log_actual.actividad_reciente.insert(
                0,
                EventoActividad(
                    fecha=fecha_hora_accion,
                    archivo=doc.nombre_original,
                    estado="Éxito",
                    detalle=f"Organizado como: {resultado.nombre_nuevo}",
                ),
            )
            log_actual.actividad_reciente = log_actual.actividad_reciente[:40]
            guardar_log_en_drive(log_actual)

            if resultado.es_manual:
                st.warning(
                    f"⚠️ Requiere revisión manual en pantalla: {resultado.nombre_nuevo}"
                )
            else:
                st.success(
                    f"✅ Sincronizado correctamente: {resultado.nombre_nuevo}"
                )

            if index < total_docs - 1:
                time.sleep(1)

        except Exception as e:
            error_msg = str(e)
            errores_lote.append(
                RuntimeError(f"{doc.nombre_original}: {error_msg}")
            )
            capturar_excepcion_monitoreo(e)
            logger.error(
                "document_processing_failed",
                archivo=doc.nombre_original,
                error=error_msg,
            )
            st.error(f"❌ Error en {doc.nombre_original}: {error_msg}")

            st.session_state.archivos_listos[clave_error] = doc.contenido_bytes
            st.session_state.archivos_con_error[clave_error] = doc

            log_actual.actividad_reciente.insert(
                0,
                EventoActividad(
                    fecha=fecha_hora_accion,
                    archivo=doc.nombre_original,
                    estado="Error",
                    detalle=error_msg[:150],
                ),
            )
            log_actual.actividad_reciente = log_actual.actividad_reciente[:40]
            guardar_log_en_drive(log_actual)

        progreso.progress((index + 1) / total_docs)

    if errores_lote:
        try:
            raise ExceptionGroup(
                "Errores ocurridos durante el lote de documentos", errores_lote
            )
        except ExceptionGroup as eg:
            logger.warning(
                "batch_completed_with_errors", total_errores=len(eg.exceptions)
            )

    status_text.text(
        "✨ ¡Proceso finalizado! Historial de control actualizado en la nube."
    )
    return log_actual


# ==============================================================================
# 7. INTERFAZ DE USUARIO (STREAMLIT)
# ==============================================================================
archivos_cargados = st.file_uploader(
    "Arrastra aquí los PDFs o imágenes de las pólizas (nuevas o ya nombradas para volver a descargar):",
    type=["pdf", "jpg", "jpeg", "png"],
    accept_multiple_files=True,
    key="uploader_polizas",
)

# Cargar el registro actual de Drive
log_completo = cargar_log_desde_drive(forzar_recarga=False)

if archivos_cargados:
    documentos_subidos = preparar_documentos_entrada(archivos_cargados)
    estrategia_cache_ui = EstrategiaRecuperacionHistorica()

    docs_ya_nombrados: list[tuple[DocumentoEntrada, ResultadoResolucion]] = []
    docs_ineditos: list[DocumentoEntrada] = []

    for doc_item in documentos_subidos:
        if doc_item.hash_sha256 in log_completo.procesados:
            res_cache = estrategia_cache_ui.resolver(doc_item, log_completo)
            docs_ya_nombrados.append((doc_item, res_cache))
        else:
            docs_ineditos.append(doc_item)

    st.subheader(
        f"📋 Archivos cargados: {len(documentos_subidos)} "
        f"({len(docs_ineditos)} nuevo(s) | {len(docs_ya_nombrados)} ya nombrado(s))"
    )

    # ♻️ PANEL DE RECUPERACIÓN INMEDIATA POR OLVIDO (SIN CONSUMIR IA)
    if docs_ya_nombrados:
        with st.container(border=True):
            st.markdown(
                f"### ♻️ Documentos Ya Nombrados Detectados ({len(docs_ya_nombrados)})"
            )
            st.info(
                "Estos archivos ya fueron nombrados anteriormente en tu historial de Google Drive. "
                "Puedes descargarlos de inmediato sin consumir créditos de IA."
            )

            col_rec1, col_rec2 = st.columns(2)

            with col_rec1:
                archivos_rec_zip = {
                    res.nombre_nuevo: doc.contenido_bytes
                    for doc, res in docs_ya_nombrados
                }
                zip_recuperados_bytes = construir_zip_en_memoria(
                    archivos_rec_zip
                )
                st.download_button(
                    label=f"💾 Descargar ZIP de Ya Nombrados ({len(docs_ya_nombrados)})",
                    data=zip_recuperados_bytes,
                    file_name="polizas_recuperadas.zip",
                    mime="application/zip",
                    use_container_width=True,
                    key="btn_zip_recuperados",
                )

            with col_rec2:
                if st.button(
                    "📥 Enviar a Bandeja Principal / Editor Manual",
                    use_container_width=True,
                    key="btn_cargar_recuperados_bandeja",
                ):
                    for doc_rec, res_rec in docs_ya_nombrados:
                        registrar_documento_en_sesion(doc_rec, res_rec)
                    st.session_state.toast_pendiente = (
                        f"{len(docs_ya_nombrados)} documento(s) agregados a la bandeja y al editor."
                    )
                    st.rerun()

            with st.expander(
                "📄 Ver y descargar individualmente los documentos ya nombrados",
                expanded=True,
            ):
                for idx_rec, (doc_rec, res_rec) in enumerate(docs_ya_nombrados):
                    reg_hist = log_completo.procesados[doc_rec.hash_sha256]
                    fecha_rev_txt = (
                        reg_hist.fecha_revision
                        if reg_hist.fecha_revision
                        else "Sin fecha registrada"
                    )
                    st.caption(
                        f"Archivo original: `{doc_rec.nombre_original}` • "
                        f"Revisado el: **{fecha_rev_txt}**"
                    )
                    st.download_button(
                        label=f"⬇️ Volver a descargar: {res_rec.nombre_nuevo}",
                        data=doc_rec.contenido_bytes,
                        file_name=res_rec.nombre_nuevo,
                        mime=obtener_mime_por_extension(doc_rec.extension),
                        key=f"rec_dl_{idx_rec}_{doc_rec.hash_sha256}",
                    )

    col_btn1, col_btn2 = st.columns(2)

    with col_btn1:
        if st.button(
            "🔄 Limpiar progreso de esta tanda",
            use_container_width=True,
            key="btn_limpiar_lote",
        ):
            st.session_state.archivos_listos = {}
            st.session_state.archivos_con_error = {}
            st.session_state.metadatos_lote = {}
            st.rerun()

    with col_btn2:
        etiqueta_boton_ia = (
            f"🚀 Procesar {len(docs_ineditos)} Nuevo(s) con IA"
            if docs_ineditos
            else "🚀 Procesar Lote (Todo en Historial)"
        )
        iniciar_lote = st.button(
            etiqueta_boton_ia,
            type="primary",
            use_container_width=True,
            key="btn_iniciar_lote",
        )

    if iniciar_lote:
        log_completo = procesar_lote_documentos(
            documentos_subidos, es_reintento=False
        )

# ⚠️ PANEL DE REINTENTO EXCLUSIVO PARA ARCHIVOS CON [ERROR]
if st.session_state.archivos_con_error:
    cantidad_errores = len(st.session_state.archivos_con_error)
    st.markdown("---")
    st.warning(
        f"⚠️ Hay **{cantidad_errores} archivo(s)** que no pudieron completarse por tiempo de espera o cuota:"
    )

    for item_err in st.session_state.archivos_con_error.values():
        nombre_err = (
            item_err.nombre_original
            if isinstance(item_err, DocumentoEntrada)
            else item_err["nombre_original"]
        )
        st.caption(f"• `{nombre_err}`")

    if st.button(
        f"🔁 Reintentar únicamente los {cantidad_errores} archivo(s) con [ERROR]",
        type="primary",
        use_container_width=True,
        key="btn_reintentar_errores",
    ):
        lote_reintento: list[DocumentoEntrada] = []
        for item_err in st.session_state.archivos_con_error.values():
            if isinstance(item_err, DocumentoEntrada):
                lote_reintento.append(item_err)
            else:
                contenido_err = item_err["bytes"]
                nombre_err = item_err["nombre_original"]
                lote_reintento.append(
                    DocumentoEntrada(
                        nombre_original=nombre_err,
                        contenido_bytes=contenido_err,
                        extension=os.path.splitext(nombre_err)[1].lower(),
                        hash_sha256=hashlib.sha256(contenido_err).hexdigest(),
                    )
                )
        log_completo = procesar_lote_documentos(
            lote_reintento, es_reintento=True
        )
        time.sleep(1)
        st.rerun()

# ✏️ PANEL DE EDICIÓN MANUAL EN PANTALLA ([MANUAL] Y CORRECCIÓN GENERAL)
if st.session_state.metadatos_lote:
    st.markdown("---")

    lista_meta = sorted(
        st.session_state.metadatos_lote.values(),
        key=lambda x: (not x["es_manual"], x["nombre_original"]),
    )
    cantidad_manuales = sum(1 for m in lista_meta if m["es_manual"])

    titulo_expander = (
        f"✏️ Editor Manual de Nombres ({cantidad_manuales} pendiente(s) de revisión [MANUAL])"
        if cantidad_manuales > 0
        else "✏️ Editor Manual de Nombres (Ajustar o corregir cualquier póliza antes de descargar)"
    )

    with st.expander(titulo_expander, expanded=(cantidad_manuales > 0)):
        st.markdown(
            "Selecciona un documento para completar sus datos o corregir su nombre. "
            "Al guardar, se actualizará tanto el archivo en el **.ZIP** como la base de datos en **Google Drive**."
        )

        opciones_selector = {
            f"{'⚠️ [MANUAL] ' if m['es_manual'] else '✅ '}{m['nombre_original']} ➔ {m['nombre_actual']}": m[
                "hash"
            ]
            for m in lista_meta
        }

        etiqueta_seleccionada = st.selectbox(
            "Archivo a editar:",
            options=list(opciones_selector.keys()),
            key="select_archivo_editar",
        )
        hash_seleccionado = opciones_selector[etiqueta_seleccionada]
        meta_actual = st.session_state.metadatos_lote[hash_seleccionado]

        st.download_button(
            label=f"👁️ Abrir documento original ({meta_actual['nombre_original']}) para verificar datos",
            data=meta_actual["bytes"],
            file_name=meta_actual["nombre_original"],
            mime=obtener_mime_por_extension(meta_actual["extension"]),
            key=f"ver_orig_{hash_seleccionado}",
        )

        with st.form(key=f"form_edicion_{hash_seleccionado}"):
            col_f1, col_f2 = st.columns(2)
            with col_f1:
                input_cliente = st.text_input(
                    "Cliente o Razón Social:",
                    value=meta_actual["cliente"],
                    placeholder="Ej. FARMACIA PUJOLS SRL",
                )
                input_poliza = st.text_input(
                    "Número de Póliza:",
                    value=meta_actual["numero_poliza"],
                    placeholder="Ej. 01-0023456-0",
                )
                input_f_inicio = st.text_input(
                    "Vigencia Desde (DD-MM-AAAA):",
                    value=meta_actual["fecha_inicio"],
                    placeholder="Ej. 13-05-2026",
                )

            with col_f2:
                input_concepto = st.text_input(
                    "Concepto / Movimiento:",
                    value=meta_actual["concepto"],
                    placeholder="Ej. RENOVACIÓN / FACTURA AJUSTE",
                )
                st.text_input(
                    "Extensión del archivo:",
                    value=meta_actual["extension"].upper(),
                    disabled=True,
                )
                input_f_fin = st.text_input(
                    "Vigencia Hasta (DD-MM-AAAA):",
                    value=meta_actual["fecha_fin"],
                    placeholder="Ej. 31-05-2026",
                )

            guardar_edicion = st.form_submit_button(
                "💾 Guardar cambios y sincronizar con Google Drive",
                type="primary",
                use_container_width=True,
            )

            if guardar_edicion:
                if not input_cliente.strip() or not input_poliza.strip():
                    st.error(
                        "⚠️ Debes completar al menos el Cliente/Razón Social y el Número de Póliza."
                    )
                else:
                    nuevo_nombre_editado = construir_nombre_estandar(
                        cliente=input_cliente,
                        concepto=input_concepto,
                        numero_poliza=input_poliza,
                        fecha_inicio=input_f_inicio,
                        fecha_fin=input_f_fin,
                        extension=meta_actual["extension"],
                    )

                    nombre_anterior = meta_actual["nombre_actual"]
                    fecha_hora_edicion = datetime.now().strftime(
                        "%d/%m/%Y %H:%M:%S"
                    )

                    # 1. Reemplazar en la lista de descargas de la sesión
                    st.session_state.archivos_listos.pop(nombre_anterior, None)
                    st.session_state.archivos_listos[nuevo_nombre_editado] = (
                        meta_actual["bytes"]
                    )

                    # 2. Actualizar metadatos en memoria
                    meta_actual["nombre_actual"] = nuevo_nombre_editado
                    meta_actual["es_manual"] = False
                    meta_actual["cliente"] = input_cliente.strip().upper()
                    meta_actual["concepto"] = (
                        input_concepto.strip().upper()
                        if input_concepto.strip()
                        else "DOCUMENTO"
                    )
                    meta_actual["numero_poliza"] = input_poliza.strip().upper()
                    meta_actual["fecha_inicio"] = corregir_formato_fecha(
                        input_f_inicio
                    )
                    meta_actual["fecha_fin"] = corregir_formato_fecha(
                        input_f_fin
                    )

                    # 3. Sincronizar cambio con el archivo JSON en Google Drive
                    log_edicion = cargar_log_desde_drive(forzar_recarga=True)
                    log_edicion.procesados[hash_seleccionado] = (
                        RegistroHistoricoDrive(
                            nombre_original=meta_actual["nombre_original"],
                            nombre_nuevo=nuevo_nombre_editado,
                            fecha_revision=fecha_hora_edicion.split()[0],
                        )
                    )
                    log_edicion.actividad_reciente.insert(
                        0,
                        EventoActividad(
                            fecha=fecha_hora_edicion,
                            archivo=meta_actual["nombre_original"],
                            estado="Éxito",
                            detalle=f"Editado manualmente: {nuevo_nombre_editado}",
                        ),
                    )
                    log_edicion.actividad_reciente = (
                        log_edicion.actividad_reciente[:40]
                    )
                    guardar_log_en_drive(log_edicion)

                    st.session_state.toast_pendiente = (
                        f"Nombre actualizado a: {nuevo_nombre_editado}"
                    )
                    st.rerun()

# 📦 SECCIÓN DE DESCARGAS DE LA BANDEJA ACTIVA
archivos_exitosos = {
    k: v
    for k, v in st.session_state.archivos_listos.items()
    if not k.startswith("[ERROR]")
}

if st.session_state.archivos_listos:
    st.markdown("---")
    st.subheader(
        f"📦 Resultados listos ({len(archivos_exitosos)} disponibles de {len(st.session_state.archivos_listos)} procesados)"
    )

    if archivos_exitosos:
        zip_lote_bytes = construir_zip_en_memoria(archivos_exitosos)

        st.download_button(
            label="💾 Descargar TODO el Lote Organizado (.ZIP)",
            data=zip_lote_bytes,
            file_name="polizas_organizadas.zip",
            mime="application/zip",
            use_container_width=True,
            key="btn_zip_completo",
        )

        st.markdown("### 📄 Descargas Individuales")
        st.markdown(
            "Haz clic en cualquier archivo procesado para guardarlo de nuevo con su nombre estructurado:"
        )

        for nombre_archivo, contenido_bytes in archivos_exitosos.items():
            llave_boton = hashlib.md5(
                nombre_archivo.encode("utf-8")
            ).hexdigest()
            ext_archivo = os.path.splitext(nombre_archivo)[1].lower()

            st.download_button(
                label=f"⬇️ Descargar: {nombre_archivo}",
                data=contenido_bytes,
                file_name=nombre_archivo,
                mime=obtener_mime_por_extension(ext_archivo),
                key=f"final_dl_{llave_boton}",
            )

# 🔍 CONSULTA DE PÓLIZAS YA NOMBRADAS EN DRIVE
st.markdown("---")
with st.expander(
    "🔍 Buscar en Histórico de Pólizas Ya Nombradas (Google Drive)",
    expanded=False,
):
    st.caption(
        "Consulta qué archivo original corresponde a una póliza ya nombrada para ubicarlo en tu PC o QNAP y volver a descargarlo."
    )
    col_s1, col_s2 = st.columns([3, 1])
    with col_s1:
        termino_busqueda = st.text_input(
            "Buscar por cliente, número de póliza o nombre original:",
            placeholder="Ej. FARMACIA PUJOLS o 01-0023456",
            key="buscador_historial_drive",
        )
    with col_s2:
        st.write("")
        st.write("")
        if st.button(
            "🔄 Refrescar Drive",
            use_container_width=True,
            key="btn_sync_drive",
        ):
            log_completo = cargar_log_desde_drive(forzar_recarga=True)
            st.rerun()

    items_drive = list(log_completo.procesados.items())
    if termino_busqueda.strip():
        q = termino_busqueda.strip().lower()
        filtrados = [
            (h, r)
            for h, r in items_drive
            if q in r.nombre_nuevo.lower() or q in r.nombre_original.lower()
        ]
    else:
        filtrados = list(reversed(items_drive))[:15]

    if filtrados:
        for idx_busq, (hash_hist, reg) in enumerate(filtrados[:25]):
            fecha_hist_txt = (
                reg.fecha_revision if reg.fecha_revision else "Sin fecha"
            )
            st.markdown(
                f"- **{reg.nombre_nuevo}**  \n"
                f"  Archivo original: `{reg.nombre_original}` | Fecha revisión: `{fecha_hist_txt}`"
            )
            if hash_hist in st.session_state.metadatos_lote:
                meta_mem = st.session_state.metadatos_lote[hash_hist]
                st.download_button(
                    label=f"⬇️ Descargar desde memoria: {meta_mem['nombre_actual']}",
                    data=meta_mem["bytes"],
                    file_name=meta_mem["nombre_actual"],
                    mime=obtener_mime_por_extension(meta_mem["extension"]),
                    key=f"search_dl_{idx_busq}_{hash_hist}",
                )
    else:
        st.info("No se encontraron pólizas que coincidan con ese criterio.")

# 📊 SECCIÓN DE AUDITORÍA
st.markdown("---")
with st.expander(
    "📊 Panel de Control e Historial de Errores (Google Drive)", expanded=True
):
    col1, col2 = st.columns(2)
    col1.metric("Pólizas en Base de Datos", len(log_completo.procesados))
    col2.metric(
        "Eventos de Actividad Grabados",
        len(log_completo.actividad_reciente),
    )

    actividades = log_completo.actividad_reciente
    if actividades:
        st.markdown("**Últimos movimientos detectados en tu cuenta:**")
        for act in actividades:
            if act.estado == "Éxito":
                st.caption(
                    f"🟢 **[{act.fecha}]** {act.archivo} ➔ *{act.detalle}*"
                )
            else:
                st.caption(
                    f"🔴 **[{act.fecha}] FALLÓ:** {act.archivo} ➔ `{act.detalle}`"
                )
    else:
        st.info(
            "No se registran movimientos en el historial de actividad de este archivo JSON."
        )
