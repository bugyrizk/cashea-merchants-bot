from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_PATH = BASE_DIR / "preguntas_cashea.json"
CONFIG_PATH = BASE_DIR / "config_cashea.json"
STATUS_PATH = BASE_DIR / "estado_bot.json"
DASHBOARD_PATH = BASE_DIR / "dashboard_movil.html"
IMAGE_CACHE_DIR = BASE_DIR / "cache_imagenes"

_db_lock = threading.Lock()
_config_lock = threading.Lock()
_status_lock = threading.Lock()
_bot_proc: subprocess.Popen[Any] | None = None

VALID_CATEGORIES = {"precio", "stock", "envio", "cuotas", "garantia", "otro"}
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"


class AnalisisPreguntaIA(BaseModel):
    categoria: Literal["precio", "stock", "envio", "cuotas", "garantia", "otro"] = Field(
        description="Categoría principal de la consulta del cliente."
    )
    borrador: str = Field(
        description="Respuesta comercial amable, corta y directa en español (máximo 3 líneas)."
    )


def _limitar_tres_lineas(texto: str) -> str:
    lineas = [linea.strip() for linea in (texto or "").splitlines() if linea.strip()]
    return "\n".join(lineas[:3]) if lineas else ""


def generar_borrador_ia_servidor(
    producto: str,
    pregunta: str,
    sku: str = "",
    precio: str = "",
    stock: str = "",
    cuotas: str = "",
    descripcion: str = "",
) -> tuple[str, str]:
    """Clasifica y redacta un borrador con Gemini usando los datos reales del producto."""
    fallback = (
        "¡Hola! Gracias por tu consulta sobre este producto.\n"
        "Con gusto te ayudamos, por favor indícanos cualquier detalle adicional que necesites confirmar.\n"
        "¡Quedamos atentos para asistirte con tu compra por Cashea!"
    )

    with _config_lock:
        cfg = cargar_config()
    api_key = (cfg.get("gemini_api_key") or "").strip()
    if not api_key or api_key == "tu_api_key_de_gemini_aqui":
        return "otro", fallback

    try:
        cliente = genai.Client(api_key=api_key)
        ficha_lines = [f"Producto: {producto}"]
        if sku:
            ficha_lines.append(f"SKU: {sku}")
        if precio:
            ficha_lines.append(f"Precio: {precio}")
        if stock:
            ficha_lines.append(f"Stock: {stock}")
        if cuotas:
            ficha_lines.append(f"Financiamiento: {cuotas}")
        if descripcion:
            ficha_lines.append(f"Descripción: {descripcion[:450]}")

        prompt = (
            "Eres un asistente de ventas para un comercio en Cashea Merchants (Venezuela).\n"
            "Analiza la siguiente pregunta de un cliente y devuelve ÚNICAMENTE un JSON válido con:\n"
            '- "categoria": una de estas exactas -> "precio", "stock", "envio", "cuotas", "garantia", "otro".\n'
            '- "borrador": una respuesta comercial amable, corta y directa en español (máximo 3 líneas, sin markdown ni viñetas, sin compartir teléfonos ni redes sociales).\n'
            "Usa los datos reales del producto si están disponibles abajo; no inventes datos que no aparezcan.\n\n"
            + "\n".join(ficha_lines)
            + f"\nPregunta del cliente: {pregunta}\n"
        )
        response = cliente.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=AnalisisPreguntaIA,
                temperature=0.35,
            ),
        )
        parsed = json.loads((response.text or "").strip())
        cat = str(parsed.get("categoria", "otro")).strip().lower()
        if cat not in VALID_CATEGORIES:
            cat = "otro"
        borrador = _limitar_tres_lineas(str(parsed.get("borrador", "")).strip()) or fallback
        return cat, borrador
    except Exception:
        return "otro", fallback


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(data, tmp_file, ensure_ascii=False, indent=2)
            tmp_file.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return default
        return json.loads(raw)
    except (json.JSONDecodeError, OSError):
        return default


# ---------------------------------------------------------------------------
# Persistencia de preguntas
# ---------------------------------------------------------------------------


def asegurar_db() -> None:
    """Crea preguntas_cashea.json como [] si no existe."""
    if not DB_PATH.exists():
        DB_PATH.write_text("[]\n", encoding="utf-8")


def cargar_preguntas() -> list[dict[str, Any]]:
    asegurar_db()
    data = _read_json(DB_PATH, [])
    return data if isinstance(data, list) else []


def guardar_preguntas(preguntas: list[dict[str, Any]]) -> None:
    _atomic_write_json(DB_PATH, preguntas)


# ---------------------------------------------------------------------------
# Persistencia de configuración (usuario/clave Cashea, Gemini, notificaciones)
# ---------------------------------------------------------------------------


DEFAULT_QUICK_REPLIES: list[dict[str, str]] = [
    {
        "id": "qr-disponible",
        "titulo": "Disponible",
        "texto": "¡Hola! Sí, tenemos este producto disponible. Puedes realizar tu compra directamente por Cashea.",
    },
    {
        "id": "qr-envio",
        "titulo": "Envíos nacionales MRW",
        "texto": "¡Hola! Hacemos envíos a nivel nacional por MRW mediante Cashea Envío, solo debes colocar la agencia más cercana a ti al comprar.",
    },
    {
        "id": "qr-agotado",
        "titulo": "Sin stock por ahora",
        "texto": "¡Hola! Por el momento este modelo está agotado, pero tenemos otras opciones similares disponibles en nuestro catálogo de Cashea.",
    },
]


def _default_config() -> dict[str, Any]:
    env_gemini = os.getenv("GEMINI_API_KEY", "").strip()
    if env_gemini == "tu_api_key_de_gemini_aqui":
        env_gemini = ""
    return {
        "cashea_email": os.getenv("CASHEA_EMAIL", "").strip(),
        "cashea_password": os.getenv("CASHEA_PASSWORD", "").strip(),
        "gemini_api_key": env_gemini,
        "intervalo_segundos": max(15, int(os.getenv("INTERVALO_SEGUNDOS", "600") or "600")),
        "horario_inicio": os.getenv("HORARIO_INICIO", "08:00").strip() or "08:00",
        "horario_fin": os.getenv("HORARIO_FIN", "00:00").strip() or "00:00",
        "ntfy_topic": os.getenv("NTFY_TOPIC", "").strip(),
        "ntfy_server": (os.getenv("NTFY_SERVER", "https://ntfy.sh").strip() or "https://ntfy.sh").rstrip("/"),
        "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        "dashboard_url": os.getenv("DASHBOARD_URL", "").strip(),
        "respuestas_rapidas": list(DEFAULT_QUICK_REPLIES),
        "actualizado_en": utc_now_iso(),
    }


def cargar_config() -> dict[str, Any]:
    defaults = _default_config()
    if not CONFIG_PATH.exists():
        _atomic_write_json(CONFIG_PATH, defaults)
        return defaults
    stored = _read_json(CONFIG_PATH, {})
    if not isinstance(stored, dict):
        return defaults
    merged = {**defaults, **stored}
    return merged


def guardar_config(cfg: dict[str, Any]) -> dict[str, Any]:
    cfg["actualizado_en"] = utc_now_iso()
    _atomic_write_json(CONFIG_PATH, cfg)
    return cfg


def config_publica(cfg: dict[str, Any]) -> dict[str, Any]:
    """Devuelve la configuración para el navegador sin exponer secretos en claro."""
    return {
        "cashea_email": cfg.get("cashea_email", ""),
        "tiene_password": bool((cfg.get("cashea_password") or "").strip()),
        "tiene_gemini_key": bool((cfg.get("gemini_api_key") or "").strip()),
        "intervalo_segundos": int(cfg.get("intervalo_segundos") or 600),
        "horario_inicio": cfg.get("horario_inicio") or "08:00",
        "horario_fin": cfg.get("horario_fin") or "00:00",
        "ntfy_topic": cfg.get("ntfy_topic", ""),
        "ntfy_server": cfg.get("ntfy_server", "https://ntfy.sh"),
        "tiene_telegram_token": bool((cfg.get("telegram_bot_token") or "").strip()),
        "telegram_chat_id": cfg.get("telegram_chat_id", ""),
        "dashboard_url": cfg.get("dashboard_url", ""),
        "respuestas_rapidas": cfg.get("respuestas_rapidas", list(DEFAULT_QUICK_REPLIES)),
        "actualizado_en": cfg.get("actualizado_en", ""),
    }


# ---------------------------------------------------------------------------
# Estado en vivo del bot
# ---------------------------------------------------------------------------


def _default_status() -> dict[str, Any]:
    return {
        "estado": "iniciando",
        "mensaje": "Esperando conexión del bot...",
        "ultima_revision": "",
        "forzar_revision": False,
        "baseline_sincronizado": False,
        "cambiar_cuenta_pendiente": False,
        "comercio_actual": "",
        "actualizado_en": utc_now_iso(),
    }


def cargar_estado_bot() -> dict[str, Any]:
    defaults = _default_status()
    stored = _read_json(STATUS_PATH, {})
    if not isinstance(stored, dict):
        return defaults
    return {**defaults, **stored}


def guardar_estado_bot(status: dict[str, Any]) -> dict[str, Any]:
    status["actualizado_en"] = utc_now_iso()
    _atomic_write_json(STATUS_PATH, status)
    return status


# ---------------------------------------------------------------------------
# Notificaciones push a móviles (ntfy.sh + Telegram)
# ---------------------------------------------------------------------------


def _enviar_ntfy(cfg: dict[str, Any], titulo: str, mensaje: str) -> tuple[bool, str]:
    topic = (cfg.get("ntfy_topic") or "").strip()
    if not topic:
        return False, "ntfy no configurado"

    server = (cfg.get("ntfy_server") or "https://ntfy.sh").strip().rstrip("/")
    url = f"{server}/{urllib.parse.quote(topic, safe='')}"
    headers = {
        "Title": titulo.encode("utf-8").decode("latin-1", errors="ignore") or "Cashea Preguntas",
        "Priority": "high",
        "Tags": "speech_balloon,shopping",
        "Content-Type": "text/plain; charset=utf-8",
    }
    dash_url = (cfg.get("dashboard_url") or "").strip()
    if dash_url.startswith("http://") or dash_url.startswith("https://"):
        headers["Click"] = dash_url

    req = urllib.request.Request(url, data=mensaje.encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300, f"ntfy HTTP {resp.status}"
    except Exception as exc:
        return False, f"ntfy error: {exc}"


def _enviar_telegram(cfg: dict[str, Any], texto: str) -> tuple[bool, str]:
    token = (cfg.get("telegram_bot_token") or "").strip()
    chat_id = (cfg.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        return False, "Telegram no configurado"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": texto,
            "disable_web_page_preview": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300, f"Telegram HTTP {resp.status}"
    except Exception as exc:
        return False, f"Telegram error: {exc}"


def despachar_notificaciones(titulo: str, cuerpo: str) -> dict[str, Any]:
    with _config_lock:
        cfg = cargar_config()

    resultados: dict[str, Any] = {}
    if (cfg.get("ntfy_topic") or "").strip():
        ok, detail = _enviar_ntfy(cfg, titulo, cuerpo)
        resultados["ntfy"] = {"ok": ok, "detalle": detail}

    if (cfg.get("telegram_bot_token") or "").strip() and (cfg.get("telegram_chat_id") or "").strip():
        ok, detail = _enviar_telegram(cfg, f"{titulo}\n\n{cuerpo}")
        resultados["telegram"] = {"ok": ok, "detalle": detail}

    return resultados


def notificar_nuevas_preguntas_async(nuevas: list[dict[str, Any]]) -> None:
    if not nuevas:
        return

    with _config_lock:
        cfg = cargar_config()
    dash_url = (cfg.get("dashboard_url") or "").strip()

    if len(nuevas) == 1:
        p = nuevas[0]
        titulo = f"Nueva pregunta ({p.get('categoria', 'otro')})"
        cuerpo = (
            f"Producto: {p.get('producto', 'Producto Cashea')}\n"
            f"Pregunta: {p.get('pregunta', '')}"
        )
        if p.get("borrador_ia"):
            cuerpo += f"\n\nBorrador IA:\n{p['borrador_ia']}"
    else:
        titulo = f"{len(nuevas)} nuevas preguntas en Cashea"
        resumen = [
            f"- {p.get('producto', 'Producto')}: {p.get('pregunta', '')[:90]}"
            for p in nuevas[:5]
        ]
        cuerpo = "\n".join(resumen)
        if len(nuevas) > 5:
            cuerpo += f"\n... y {len(nuevas) - 5} más."

    if dash_url:
        cuerpo += f"\n\nResponder aquí: {dash_url}"

    threading.Thread(
        target=despachar_notificaciones,
        args=(titulo, cuerpo),
        daemon=True,
    ).start()


# ---------------------------------------------------------------------------
# Modelos Pydantic
# ---------------------------------------------------------------------------


class PreguntaNueva(BaseModel):
    hash: str = Field(..., min_length=4, max_length=128)
    question_id: str = Field(default="")
    producto: str = Field(default="Producto sin título")
    sku: str = Field(default="")
    cliente: str = Field(default="")
    imagen_url: str = Field(default="")
    producto_url: str = Field(default="")
    producto_precio: str = Field(default="")
    producto_stock: str = Field(default="")
    producto_cuotas: str = Field(default="")
    producto_descripcion: str = Field(default="")
    pregunta: str = Field(..., min_length=1)
    fecha: str = Field(default="")
    categoria: str = Field(default="otro")
    borrador_ia: str = Field(default="")
    estado: str = Field(default="pendiente")
    respuesta_manual: str = Field(default="")
    respuesta_fecha: str = Field(default="")


class ResponderPayload(BaseModel):
    hash: str = Field(..., min_length=4, max_length=128)
    respuesta: str = Field(..., min_length=1)
    auto_publicar: bool = True


class MarcarPublicadaPayload(BaseModel):
    hash: str = Field(..., min_length=4, max_length=128)


class ReportarPayload(BaseModel):
    hash: str = Field(..., min_length=4, max_length=128)
    motivo: str = Field(..., min_length=1)
    detalle: str = Field(default="")


class RespuestaRapidaItem(BaseModel):
    id: str = Field(default="")
    titulo: str = Field(..., min_length=1, max_length=80)
    texto: str = Field(..., min_length=1, max_length=500)


class ConfigUpdatePayload(BaseModel):
    cashea_email: str | None = None
    cashea_password: str | None = None
    gemini_api_key: str | None = None
    intervalo_segundos: int | None = None
    horario_inicio: str | None = None
    horario_fin: str | None = None
    ntfy_topic: str | None = None
    ntfy_server: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    dashboard_url: str | None = None


class EstadoBotPayload(BaseModel):
    estado: str
    mensaje: str = ""
    ultima_revision: str | None = None
    forzar_revision: bool | None = None
    cambiar_cuenta_pendiente: bool | None = None
    comercio_actual: str | None = None
    notificar_alerta: bool = False


# ---------------------------------------------------------------------------
# App FastAPI
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    with _db_lock:
        asegurar_db()
    with _config_lock:
        cargar_config()
    with _status_lock:
        guardar_estado_bot(cargar_estado_bot())
    yield


app = FastAPI(
    title="Cashea Merchants - Gestor de Preguntas",
    version="1.1.0",
    description="Backend FastAPI, persistencia JSON, configuración remota móvil y notificaciones push para Cashea Merchants.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/manifest.webmanifest")
def servir_manifest() -> Response:
    manifest = {
        "name": "Cashea Merchants Bot",
        "short_name": "Cashea Bot",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#FFFFFF",
        "theme_color": "#FFDE54",
        "description": "Gestión de preguntas y herramientas de Cashea Merchants.",
    }
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.post("/api/iniciar_bot_login")
def iniciar_bot_login_pc() -> dict[str, Any]:
    """Abre la app nativa Windows WebView2 (app_cashea.py) para iniciar sesión manualmente sin bloqueo anti-bot."""
    global _bot_proc
    app_script = BASE_DIR / "app_cashea.py"
    if not app_script.exists():
        raise HTTPException(status_code=404, detail="No se encontró app_cashea.py")

    if _bot_proc is not None and _bot_proc.poll() is None:
        return {"ok": True, "ya_activo": True, "mensaje": "La app nativa de Cashea ya está abierta en el PC."}

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

    try:
        _bot_proc = subprocess.Popen(
            [sys.executable, str(app_script)],
            cwd=str(BASE_DIR),
            creationflags=creationflags,
        )
        return {"ok": True, "ya_activo": False, "pid": _bot_proc.pid, "mensaje": "Mini ventana nativa de Cashea abierta en el PC."}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo abrir la app nativa: {exc}")


@app.get("/", response_class=FileResponse)
def servir_dashboard() -> FileResponse:
    if not DASHBOARD_PATH.exists():
        raise HTTPException(status_code=404, detail="No se encontró dashboard_movil.html")
    return FileResponse(
        DASHBOARD_PATH,
        media_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/api/imagen_proxy")
def proxy_imagen_producto(url: str = Query(..., min_length=8, max_length=2048)) -> Response:
    """Descarga y cachea localmente la foto del producto para mostrarla siempre en el bot/móvil sin bloqueos."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL de imagen inválida.")

    IMAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:24]
    meta_path = IMAGE_CACHE_DIR / f"{key}.ctype"
    data_path = IMAGE_CACHE_DIR / f"{key}.bin"

    if data_path.exists() and meta_path.exists():
        ctype = meta_path.read_text(encoding="utf-8").strip() or "image/jpeg"
        return Response(
            content=data_path.read_bytes(),
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    req = urllib.request.Request(
        url.strip(),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                raise HTTPException(status_code=415, detail="El recurso no es una imagen.")
            raw = resp.read(5 * 1024 * 1024 + 1)
            if len(raw) > 5 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Imagen demasiado grande.")
            data_path.write_bytes(raw)
            meta_path.write_text(ctype, encoding="utf-8")
            return Response(
                content=raw,
                media_type=ctype,
                headers={"Cache-Control": "public, max-age=86400"},
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"No se pudo descargar la imagen: {exc}")


@app.get("/api/preguntas")
def listar_preguntas() -> list[dict[str, Any]]:
    with _db_lock:
        return cargar_preguntas()


@app.post("/api/nuevas")
def agregar_preguntas_nuevas(nuevas: list[PreguntaNueva]) -> dict[str, Any]:
    meta_fields = (
        "imagen_url",
        "producto_url",
        "producto_precio",
        "producto_stock",
        "producto_cuotas",
        "producto_descripcion",
        "respuesta_fecha",
    )

    with _db_lock:
        existentes = cargar_preguntas()
        por_hash = {item.get("hash"): item for item in existentes if isinstance(item, dict) and item.get("hash")}
        por_uuid = {
            item.get("question_id"): item
            for item in existentes
            if isinstance(item, dict) and item.get("question_id")
        }

        # Completar silenciosamente foto/ficha si una pregunta ya guardada antes no los tenía (sin disparar alertas)
        hubo_backfill = False
        for item in nuevas:
            h = item.hash.strip()
            qid = (item.question_id or "").strip()
            target = por_hash.get(h) or (por_uuid.get(qid) if qid else None)
            if target is not None:
                for field in meta_fields:
                    val = (getattr(item, field, "") or "").strip()
                    if val and not (target.get(field) or "").strip():
                        target[field] = val
                        hubo_backfill = True
        if hubo_backfill:
            guardar_preguntas(existentes)

        hashes_actuales = set(por_hash.keys())
        uuids_actuales = set(por_uuid.keys())

    candidatas: list[PreguntaNueva] = []
    vistas_lote_hash: set[str] = set()
    vistas_lote_uuid: set[str] = set()
    duplicadas = 0
    for item in nuevas:
        h = item.hash.strip()
        qid = (item.question_id or "").strip()
        if h in hashes_actuales or h in vistas_lote_hash or (qid and (qid in uuids_actuales or qid in vistas_lote_uuid)):
            duplicadas += 1
            continue
        vistas_lote_hash.add(h)
        if qid:
            vistas_lote_uuid.add(qid)
        candidatas.append(item)

    with _status_lock:
        st_actual = cargar_estado_bot()
        es_baseline_inicial = not bool(st_actual.get("baseline_sincronizado")) and len(existentes) == 0

    # Enriquecer con Gemini fuera del lock si llega sin borrador (ej. desde la extensión de Chrome)
    ahora = utc_now_iso()
    enriquecidas: list[dict[str, Any]] = []
    for item in candidatas:
        producto = (item.producto or "Producto sin título").strip()
        sku = (item.sku or "").strip()
        pregunta = item.pregunta.strip()
        categoria_norm = (item.categoria or "").strip().lower()
        borrador_ia = (item.borrador_ia or "").strip()

        estado_norm = (item.estado or "pendiente").strip()
        es_pendiente_item = estado_norm == "pendiente"

        if es_pendiente_item and not borrador_ia:
            cat_ia, borrador_ia = generar_borrador_ia_servidor(
                producto,
                pregunta,
                sku=sku,
                precio=(item.producto_precio or "").strip(),
                stock=(item.producto_stock or "").strip(),
                cuotas=(item.producto_cuotas or "").strip(),
                descripcion=(item.producto_descripcion or "").strip(),
            )
            if categoria_norm not in VALID_CATEGORIES or categoria_norm == "otro":
                categoria_norm = cat_ia

        if categoria_norm not in VALID_CATEGORIES:
            categoria_norm = "otro"

        es_realmente_nueva = es_pendiente_item and (not es_baseline_inicial)
        enriquecidas.append(
            {
                "hash": item.hash.strip(),
                "question_id": (item.question_id or "").strip(),
                "producto": producto,
                "sku": sku,
                "cliente": (item.cliente or "").strip(),
                "imagen_url": (item.imagen_url or "").strip(),
                "producto_url": (item.producto_url or "").strip(),
                "producto_precio": (item.producto_precio or "").strip(),
                "producto_stock": (item.producto_stock or "").strip(),
                "producto_cuotas": (item.producto_cuotas or "").strip(),
                "producto_descripcion": (item.producto_descripcion or "").strip(),
                "pregunta": pregunta,
                "fecha": (item.fecha or "").strip(),
                "categoria": categoria_norm,
                "borrador_ia": borrador_ia,
                "respuesta_manual": (item.respuesta_manual or "").strip(),
                "respuesta_fecha": (item.respuesta_fecha or "").strip(),
                "estado": estado_norm,
                "es_nueva": es_realmente_nueva,
                "alerta_enviada": es_realmente_nueva,
                "creado_en": ahora,
                "actualizado_en": ahora,
            }
        )

    a_insertar: list[dict[str, Any]] = []
    with _db_lock:
        existentes = cargar_preguntas()
        hashes_existentes = {item.get("hash") for item in existentes if isinstance(item, dict) and item.get("hash")}
        uuids_existentes = {
            item.get("question_id")
            for item in existentes
            if isinstance(item, dict) and item.get("question_id")
        }
        for registro in enriquecidas:
            qid = registro.get("question_id") or ""
            if registro["hash"] in hashes_existentes or (qid and qid in uuids_existentes):
                duplicadas += 1
                continue
            a_insertar.append(registro)
            hashes_existentes.add(registro["hash"])
            if qid:
                uuids_existentes.add(qid)

        if a_insertar:
            actualizadas = a_insertar + existentes
            guardar_preguntas(actualizadas)
            total = len(actualizadas)
        else:
            total = len(existentes)

    with _status_lock:
        st = cargar_estado_bot()
        if not st.get("baseline_sincronizado"):
            st["baseline_sincronizado"] = True
            guardar_estado_bot(st)

    # Enviar alerta SOLO para preguntas nuevas posteriores a la carga inicial (nunca para pendientes anteriores)
    a_alertar = [item for item in a_insertar if item.get("es_nueva") is True]
    if a_alertar:
        notificar_nuevas_preguntas_async(a_alertar)

    return {
        "ok": True,
        "insertadas": len(a_insertar),
        "alertadas": len(a_alertar),
        "baseline_inicial": es_baseline_inicial,
        "duplicadas": duplicadas,
        "total": total,
    }


@app.post("/api/responder")
def guardar_respuesta(payload: ResponderPayload) -> dict[str, Any]:
    respuesta_limpia = payload.respuesta.strip()
    if not respuesta_limpia:
        raise HTTPException(status_code=400, detail="La respuesta no puede estar vacía.")

    nuevo_estado = "lista_para_enviar" if payload.auto_publicar else "respondida_manual"

    with _db_lock:
        preguntas = cargar_preguntas()
        encontrada: dict[str, Any] | None = None
        for item in preguntas:
            if item.get("hash") == payload.hash:
                item["respuesta_manual"] = respuesta_limpia
                item["estado"] = nuevo_estado
                item["actualizado_en"] = utc_now_iso()
                encontrada = item
                break

        if encontrada is None:
            raise HTTPException(status_code=404, detail=f"No existe una pregunta con hash {payload.hash}")

        guardar_preguntas(preguntas)

    if payload.auto_publicar:
        with _status_lock:
            st = cargar_estado_bot()
            st["forzar_revision"] = True
            guardar_estado_bot(st)

    return {"ok": True, "pregunta": encontrada}


@app.post("/api/marcar_publicada")
def marcar_publicada(payload: MarcarPublicadaPayload) -> dict[str, Any]:
    with _db_lock:
        preguntas = cargar_preguntas()
        encontrada: dict[str, Any] | None = None
        ahora = utc_now_iso()
        for item in preguntas:
            if item.get("hash") == payload.hash:
                item["estado"] = "publicada"
                item["publicada_en"] = ahora
                item["actualizado_en"] = ahora
                encontrada = item
                break

        if encontrada is None:
            raise HTTPException(status_code=404, detail=f"No existe una pregunta con hash {payload.hash}")

        guardar_preguntas(preguntas)
        return {"ok": True, "pregunta": encontrada}


@app.post("/api/reportar")
def reportar_pregunta(payload: ReportarPayload) -> dict[str, Any]:
    motivo_limpio = payload.motivo.strip()
    if not motivo_limpio:
        raise HTTPException(status_code=400, detail="Debes seleccionar un motivo de reporte.")

    with _db_lock:
        preguntas = cargar_preguntas()
        encontrada: dict[str, Any] | None = None
        for item in preguntas:
            if item.get("hash") == payload.hash:
                item["reporte_motivo"] = motivo_limpio
                item["reporte_detalle"] = (payload.detalle or "").strip()[:500]
                item["estado"] = "lista_para_reportar"
                item["actualizado_en"] = utc_now_iso()
                encontrada = item
                break

        if encontrada is None:
            raise HTTPException(status_code=404, detail=f"No existe una pregunta con hash {payload.hash}")

        guardar_preguntas(preguntas)

    with _status_lock:
        st = cargar_estado_bot()
        st["forzar_revision"] = True
        guardar_estado_bot(st)

    return {"ok": True, "pregunta": encontrada}


@app.post("/api/marcar_reportada")
def marcar_reportada(payload: MarcarPublicadaPayload) -> dict[str, Any]:
    with _db_lock:
        preguntas = cargar_preguntas()
        encontrada: dict[str, Any] | None = None
        ahora = utc_now_iso()
        for item in preguntas:
            if item.get("hash") == payload.hash:
                item["estado"] = "reportada"
                item["reportada_en"] = ahora
                item["actualizado_en"] = ahora
                encontrada = item
                break

        if encontrada is None:
            raise HTTPException(status_code=404, detail=f"No existe una pregunta con hash {payload.hash}")

        guardar_preguntas(preguntas)
        return {"ok": True, "pregunta": encontrada}


# ---------------------------------------------------------------------------
# Endpoints de configuración móvil, estado del bot y notificaciones
# ---------------------------------------------------------------------------


@app.get("/api/config")
def obtener_config_publica() -> dict[str, Any]:
    with _config_lock:
        return config_publica(cargar_config())


@app.get("/api/config/worker")
def obtener_config_worker(request: Request) -> dict[str, Any]:
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Acceso permitido solo desde localhost.")
    with _config_lock:
        return cargar_config()


@app.post("/api/config")
def actualizar_config(payload: ConfigUpdatePayload) -> dict[str, Any]:
    creds_cambiadas = False
    with _config_lock:
        cfg = cargar_config()

        if payload.cashea_email is not None:
            cfg["cashea_email"] = payload.cashea_email.strip()
            creds_cambiadas = True
        if payload.cashea_password is not None and payload.cashea_password != "":
            cfg["cashea_password"] = payload.cashea_password
            creds_cambiadas = True
        if payload.gemini_api_key is not None and payload.gemini_api_key.strip() != "":
            cfg["gemini_api_key"] = payload.gemini_api_key.strip()
        if payload.intervalo_segundos is not None:
            cfg["intervalo_segundos"] = max(15, min(3600, int(payload.intervalo_segundos)))
        if payload.horario_inicio is not None and payload.horario_inicio.strip():
            cfg["horario_inicio"] = payload.horario_inicio.strip()
        if payload.horario_fin is not None and payload.horario_fin.strip():
            cfg["horario_fin"] = payload.horario_fin.strip()
        if payload.ntfy_topic is not None:
            cfg["ntfy_topic"] = payload.ntfy_topic.strip()
        if payload.ntfy_server is not None and payload.ntfy_server.strip():
            cfg["ntfy_server"] = payload.ntfy_server.strip().rstrip("/")
        if payload.telegram_bot_token is not None and payload.telegram_bot_token.strip() != "":
            cfg["telegram_bot_token"] = payload.telegram_bot_token.strip()
        if payload.telegram_chat_id is not None:
            cfg["telegram_chat_id"] = payload.telegram_chat_id.strip()
        if payload.dashboard_url is not None:
            cfg["dashboard_url"] = payload.dashboard_url.strip()

        guardar_config(cfg)
        public = config_publica(cfg)

    if creds_cambiadas:
        with _status_lock:
            st = cargar_estado_bot()
            st["forzar_revision"] = True
            guardar_estado_bot(st)

    return {"ok": True, "config": public}


@app.get("/api/respuestas_rapidas")
def listar_respuestas_rapidas() -> list[dict[str, str]]:
    with _config_lock:
        cfg = cargar_config()
        items = cfg.get("respuestas_rapidas")
        return items if isinstance(items, list) else list(DEFAULT_QUICK_REPLIES)


@app.post("/api/respuestas_rapidas")
def guardar_respuestas_rapidas(items: list[RespuestaRapidaItem]) -> dict[str, Any]:
    limpias: list[dict[str, str]] = []
    for idx, it in enumerate(items):
        titulo = it.titulo.strip()
        texto = it.texto.strip()[:500]
        if not titulo or not texto:
            continue
        rid = it.id.strip() or f"qr-{idx}-{hashlib.sha256(f'{titulo}|{texto}'.encode('utf-8')).hexdigest()[:8]}"
        limpias.append({"id": rid, "titulo": titulo, "texto": texto})

    with _config_lock:
        cfg = cargar_config()
        cfg["respuestas_rapidas"] = limpias
        guardar_config(cfg)

    return {"ok": True, "respuestas_rapidas": limpias}


@app.get("/api/estado_bot")
def obtener_estado_bot() -> dict[str, Any]:
    with _status_lock:
        return cargar_estado_bot()


@app.post("/api/estado_bot")
def actualizar_estado_bot(payload: EstadoBotPayload) -> dict[str, Any]:
    with _status_lock:
        st = cargar_estado_bot()
        st["estado"] = payload.estado.strip()
        st["mensaje"] = payload.mensaje.strip()
        if st["estado"] == "activo":
            st["baseline_sincronizado"] = True
        if payload.ultima_revision is not None:
            st["ultima_revision"] = payload.ultima_revision
        if payload.forzar_revision is not None:
            st["forzar_revision"] = payload.forzar_revision
        if payload.cambiar_cuenta_pendiente is not None:
            st["cambiar_cuenta_pendiente"] = payload.cambiar_cuenta_pendiente
        if payload.comercio_actual is not None:
            st["comercio_actual"] = payload.comercio_actual.strip()
        saved = guardar_estado_bot(st)

    if payload.notificar_alerta and payload.mensaje:
        threading.Thread(
            target=despachar_notificaciones,
            args=("Alerta Cashea Bot", payload.mensaje),
            daemon=True,
        ).start()

    return {"ok": True, "estado_bot": saved}


@app.post("/api/revisar_ahora")
def solicitar_revision_inmediata() -> dict[str, Any]:
    with _status_lock:
        st = cargar_estado_bot()
        st["forzar_revision"] = True
        saved = guardar_estado_bot(st)
    return {"ok": True, "estado_bot": saved}


@app.post("/api/cambiar_cuenta")
def solicitar_cambio_cuenta() -> dict[str, Any]:
    """Cierra la sesión activa en la app nativa, limpia las preguntas de la cuenta anterior y abre /login."""
    with _db_lock:
        guardar_preguntas([])

    with _status_lock:
        st = cargar_estado_bot()
        st["estado"] = "requiere_login"
        st["mensaje"] = "Cerrando sesión anterior... Ingresa el nuevo usuario y contraseña de Cashea."
        st["cambiar_cuenta_pendiente"] = True
        st["baseline_sincronizado"] = False
        st["comercio_actual"] = ""
        st["forzar_revision"] = False
        saved = guardar_estado_bot(st)

    return {"ok": True, "estado_bot": saved}


@app.post("/api/notificaciones/probar")
def probar_notificaciones() -> dict[str, Any]:
    resultados = despachar_notificaciones(
        "Prueba de Cashea Preguntas",
        "¡Las notificaciones móviles están funcionando correctamente! Recibirás un aviso aquí cada vez que llegue una pregunta.",
    )
    if not resultados:
        raise HTTPException(
            status_code=400,
            detail="Configura primero un tema de ntfy.sh o los datos de tu bot de Telegram y guarda.",
        )
    return {"ok": True, "resultados": resultados}


if __name__ == "__main__":
    asegurar_db()
    uvicorn.run(app, host="0.0.0.0", port=8000)
