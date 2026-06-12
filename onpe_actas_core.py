"""
Núcleo: cliente ONPE y descarga de actas por código de mesa.
==============================================================

Pipeline (3 pasos), todos vía resultadosegundavuelta.onpe.gob.pe,
impersonando Chrome (curl_cffi) para evitar Cloudflare / SPA fallback:

  1. GET /presentacion-backend/actas/buscar/mesa?codigoMesa=XXXXXX&idEleccion={proceso}
     -> data: [{ "id": <id_largo>, "estadoActa": "I"/.., ... }]

  2. GET /presentacion-backend/actas/{id_largo}
     -> Retorna: {
          codigoMesa, ubigeoNivel01/02/03, nombreLocalVotacion,
          estadoActa, codigoEstadoActa, descripcionEstadoActa,
          "archivos": [{"id": <hex>, "tipo": 1|2, "descripcion": ...}]
        }
     * Tipo 1 = ACTA DE ESCRUTINIO
     * Tipo 2 = ACTA DE INSTALACIÓN Y SUFRAGIO

  3. GET /presentacion-backend/actas/file?id=<hex>
     -> Retorna: {"success": true, "data": "<URL S3 presignada, expira ~660s>"}
     -> Un GET subsiguiente a esa URL S3 descarga el archivo PDF binario.

Requiere: pip install curl_cffi --break-system-packages
"""

import json
import sys
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Set

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    sys.exit(
        "Falta curl_cffi. Instala con:\n"
        "    pip install curl_cffi --break-system-packages"
    )

BASE_URL = "https://resultadosegundavuelta.onpe.gob.pe"
IMPERSONATE = "chrome124"

# Carpetas de salida por defecto
OUTPUT_DIR = Path("output_actas")
PDF_DIR = OUTPUT_DIR / "pdfs"
JSON_DIR = OUTPUT_DIR / "json"

# Diccionario de traducción para los códigos de estado internos de la ONPE
# "estadoActa" == "I" indica Impugnada/Observada (mesa enviada al JEE).
DESCRIPCION_ESTADOS_ACTA = {
    "C": "Contabilizada",
    "D": "Digitación",
    "E": "Para envío al JEE",
    "H": "Observada",
    "T": "Digitalización",
}

# Tabla de traducción eficiente para limpiar tildes y espacios
_SLUG_TRANSLATION = str.maketrans({
    " ": "_", "Á": "A", "É": "E", "Í": "I", "Ó": "O", "Ú": "U",
    "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u"
})

def limpiar_descripcion(descripcion: str) -> str:
    """
    Normaliza descripciones para nombres de archivo seguros en una 
    sola pasada.
    """
    return descripcion.translate(_SLUG_TRANSLATION)


class OnpeClient:
    """
    Cliente HTTP para la API de resultados de ONPE (segunda 
    vuelta 2026).
    """
    def __init__(self, timeout=20, retries=3, backoff=0.5):
        # Se utiliza curl_cffi con impersonación de Chrome para evitar
        # bloqueos de Cloudflare o respuestas SPA que dificultan el 
        # scraping.
        self.session = curl_requests.Session(impersonate=IMPERSONATE)
        # Configuración de tolerancia a fallos de red.
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        # Cache local del id del proceso electoral activo para evitar
        # consultar el endpoint en cada búsqueda de mesa.
        self._id_eleccion_proceso = None

    def _get(self, path, params=None):
        """GET con reintentos. Devuelve JSON parseado, o None si HTTP 204."""
        url = f"{BASE_URL}{path}"
        last_exc = None
        for attempt in range(self.retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                if resp.status_code == 204:
                    return None
                resp.raise_for_status()
                return resp.json()
            except Exception as e:
                last_exc = e
                time.sleep(self.backoff * (2 ** attempt))
        raise RuntimeError(f"Fallo tras {self.retries} intentos en {url}: {last_exc}")

    def get_id_eleccion_proceso(self):
        """
        ID del proceso electoral activo (EG: 3, "SEP2026" [acrónimo de 
        Segunda Elección Presidencial 2026]). Se usa como parámetro 
        idEleccion en /actas/buscar/mesa.
        """
        if self._id_eleccion_proceso is not None:
            return self._id_eleccion_proceso
        data = self._get("/presentacion-backend/proceso/proceso-electoral-activo")
        payload = data.get("data", data)
        self._id_eleccion_proceso = payload.get("id")
        if self._id_eleccion_proceso is None:
            raise RuntimeError(f"No se pudo extraer idEleccion del proceso: {data}")
        return self._id_eleccion_proceso

    def buscar_mesa(self, codigo_mesa):
        """
        GET /actas/buscar/mesa?codigoMesa=XXXXXX&idEleccion={proceso}
        Devuelve el primer item de data[] (incluye el 'id' largo), o None.
        """
        id_eleccion = self.get_id_eleccion_proceso()
        resp = self._get(
            "/presentacion-backend/actas/buscar/mesa",
            params={"codigoMesa": codigo_mesa, "idEleccion": id_eleccion},
        )
        if resp is None:
            return None
        payload = resp.get("data", resp)
        items = payload if isinstance(payload, list) else [payload]
        if not items or items[0].get("id") is None:
            return None
        return items[0]

    def get_acta_detalle(self, id_acta):
        """
        GET /actas/{id_largo} -> detalle completo de la mesa, incluyendo
        archivos[] con {id, tipo, nombre, descripcion}.
        """
        return self._get(f"/presentacion-backend/actas/{id_acta}")

    def get_pdf_url(self, archivo_id):
        """
        GET /actas/file?id={archivo_id} -> URL S3 presignada (expira ~660s).
        """
        data = self._get("/presentacion-backend/actas/file", params={"id": archivo_id})
        if not data or not data.get("success"):
            return None
        return data.get("data")

    def descargar_archivo_acta(self, archivo_id, dest_path):
        """Descarga el PDF de un archivo de acta dado su id (hex string)."""
        url = self.get_pdf_url(archivo_id)
        if not url:
            return False
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        dest_path.write_bytes(resp.content)
        return True


# ---------------------------------------------------------------------------
# Helpers de interpretación del JSON de detalle
# ---------------------------------------------------------------------------

def _detalle_item(detalle_json):
    """Extrae el dict principal de data (puede venir como dict o lista de 1)."""
    if detalle_json is None:
        return None
    payload = detalle_json.get("data", detalle_json)
    if isinstance(payload, list):
        return payload[0] if payload else None
    return payload or None

def get_archivos(detalle_json):
    """Devuelve la lista archivos[] del detalle de acta, o []."""
    item = _detalle_item(detalle_json)
    return (item or {}).get("archivos") or []

def get_estado_info(detalle_json):
    """
    Devuelve un dict con la info de estado/ubicación del acta, usado tanto
    para decidir qué descargar como para el reporte:

    {
      "codigo_mesa": "036004",
      "id_largo": 3600414010110,
      "estado_acta": "I",                  # I = Impugnada/Observada
      "codigo_estado_acta": "E",           # sub-estado del flujo
      "descripcion_estado_acta": "Para envío al JEE",
      "es_impugnada": True,
      "departamento": "LIMA",
      "provincia": "LIMA",
      "distrito": "LIMA",
      "local_votacion": "UNIVERSIDAD NACIONAL MAYOR DE SAN MARCOS - ...",
    }
    """
    item = _detalle_item(detalle_json)
    if not item:
        return None

    codigo_estado = item.get("codigoEstadoActa")
    descripcion_estado = (
        item.get("descripcionEstadoActa")
        or DESCRIPCION_ESTADOS_ACTA.get(codigo_estado)
    )

    return {
        "codigo_mesa": item.get("codigoMesa"),
        "id_largo": item.get("id"),
        "estado_acta": item.get("estadoActa"),
        "codigo_estado_acta": codigo_estado,
        "descripcion_estado_acta": descripcion_estado,
        "es_impugnada": item.get("estadoActa") == "I",
        "departamento": item.get("ubigeoNivel01"),
        "provincia": item.get("ubigeoNivel02"),
        "distrito": item.get("ubigeoNivel03"),
        "local_votacion": item.get("nombreLocalVotacion"),
    }

def _resolver_tipos_permitidos(tipo_archivo):
    """Valida el argumento de entrada usando la estrategia Fail Fast."""
    normalizado = str(tipo_archivo).lower().strip()
    if normalizado == "escrutinio":
        return {1}
    if normalizado in ("instalacion", "instalación", "sufragio"):
        return {2}
    if normalizado in ("todos", "ambos"):
        return {1, 2}
    
    raise ValueError(
        f"Tipo de archivo inválido: '{tipo_archivo}'. "
        "Opciones válidas: 'escrutinio', 'instalacion', o 'todos'."
    )

# ---------------------------------------------------------------------------
# Descarga de una mesa
# ---------------------------------------------------------------------------

def descargar_acta(client, codigo_mesa, descargar_pdf=True, 
                    tipo_archivo="todos",
                    organizar_por_departamento=False,
                    json_dir=JSON_DIR, pdf_dir=PDF_DIR):
    """
    Descarga el detalle JSON y (opcionalmente) los PDFs de una mesa dada
    su codigoMesa (string/int, se normaliza a 6 dígitos).

    tipo_archivo: tipos de archivos[] a descargar.
        "todos"       -> Descarga escrutinio e instalación (por defecto).
        "escrutinio"  -> Solo acta de escrutinio (tipo 1).
        "instalacion" -> Solo acta de instalación y sufragio (tipo 2).

    organizar_por_departamento: si True, guarda JSON/PDFs en subcarpetas
        <json_dir>/<DEPARTAMENTO>/ y <pdf_dir>/<DEPARTAMENTO>/.

    Devuelve un dict con el resultado de la operación, incluyendo toda la
    info de get_estado_info() bajo la clave "estado" cuando json_ok=True.
    """
    # 0. Validar argumentos de inmediato antes de gastar recursos de red
    tipos_permitidos = _resolver_tipos_permitidos(tipo_archivo)
    codigo_mesa = str(codigo_mesa).zfill(6)

    resultado = {
        "codigo_mesa": codigo_mesa,
        "json_ok": False,
        "estado": None,
        "pdfs_ok": 0,
        "pdfs_total": 0,
        "error": None,
    }

    # Paso 1: codigoMesa -> id largo
    try:
        item = client.buscar_mesa(codigo_mesa)
    except Exception as e:
        resultado["error"] = f"buscar/mesa: {e}"
        return resultado

    if item is None:
        resultado["error"] = "mesa no encontrada o sin datos aún (HTTP 204)"
        return resultado

    # Paso 2: Obtener Detalle
    try:
        detalle_json = client.get_acta_detalle(item["id"])
    except Exception as e:
        resultado["error"] = f"actas/{{id}}: {e}"
        return resultado

    estado = get_estado_info(detalle_json)
    if estado is None:
        resultado["error"] = "data vacío en respuesta de detalle"
        return resultado

    resultado["json_ok"] = True
    resultado["estado"] = estado

    # Gestión de Directorios e I/O del JSON
    departamento = estado["departamento"] if organizar_por_departamento else None
    out_json_dir = (json_dir / departamento) if departamento else json_dir
    out_pdf_dir = (pdf_dir / departamento) if departamento else pdf_dir

    try:
        out_json_dir.mkdir(parents=True, exist_ok=True)
        with open(out_json_dir / f"{codigo_mesa}.json", "w", encoding="utf-8") as f:
            json.dump(detalle_json, f, ensure_ascii=False, indent=2)
    except IOError as e:
        resultado["error"] = f"Error guardando JSON local: {e}"
        return resultado

    if not descargar_pdf:
        return resultado

    # Paso 3: descargar PDF(s)
    archivos = [a for a in get_archivos(detalle_json) if a.get("tipo") in tipos_permitidos]
    resultado["pdfs_total"] = len(archivos)

    if not archivos:
        resultado["error"] = f"sin archivos disponibles para el tipo '{tipo_archivo}'"
        return resultado
    
    # Bucle de descarga física
    try:
        out_pdf_dir.mkdir(parents=True, exist_ok=True)
    except IOError as e:
        resultado["error"] = f"No se pudo crear directorio de PDFs: {e}"
        return resultado
        
    for archivo in archivos:
        archivo_id = archivo.get("id")
        tipo = archivo.get("tipo")
        ext = Path(archivo.get("nombre", ".pdf")).suffix or ".pdf"
        slug = limpiar_descripcion(archivo.get("descripcion", ""))
        
        dest = out_pdf_dir / f"{codigo_mesa}_t{tipo}_{slug}{ext}"
        try:
            if client.descargar_archivo_acta(archivo_id, dest):
                resultado["pdfs_ok"] += 1
        except Exception as e:
            resultado["error"] = f"descarga pdf ({archivo_id}): {e}"

    return resultado

