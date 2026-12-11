from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from google import genai
from google.genai import types
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
DEFAULT_INTERVALO = max(15, int(os.getenv("INTERVALO_SEGUNDOS", "600") or "600"))
API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
CASHEA_URL = os.getenv("CASHEA_URL", "https://merchants.cashea.app/preguntas").strip()

_raw_session_dir = os.getenv("SESION_DIR", "./sesion_cashea").strip()
SESION_DIR = Path(_raw_session_dir) if Path(_raw_session_dir).is_absolute() else (BASE_DIR / _raw_session_dir)
CONFIG_FALLBACK_PATH = BASE_DIR / "config_cashea.json"

VALID_CATEGORIES = ("precio", "stock", "envio", "cuotas", "garantia", "otro")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bot_cashea")


class AnalisisPreguntaIA(BaseModel):
    categoria: Literal["precio", "stock", "envio", "cuotas", "garantia", "otro"] = Field(
        description="Categoría principal de la consulta del cliente."
    )
    borrador: str = Field(
        description="Respuesta comercial amable, corta y directa en español (máximo 3 líneas)."
    )


def _minutos_hhmm(hhmm: str, default_min: int) -> int:
    try:
        partes = (hhmm or "").strip().split(":")
        h = int(partes[0])
        m = int(partes[1]) if len(partes) > 1 else 0
        if 0 <= h <= 24 and 0 <= m <= 59:
            return min(1440, h * 60 + m)
    except Exception:
        pass
    return default_min


def esta_en_horario_activo(inicio_str: str = "08:00", fin_str: str = "00:00") -> bool:
    now_dt = datetime.now()
    now_min = now_dt.hour * 60 + now_dt.minute
    ini = _minutos_hhmm(inicio_str, 8 * 60)
    fin = _minutos_hhmm(fin_str, 24 * 60)
    if fin == 0 and ini > 0:
        fin = 1440
    if ini == fin:
        return True
    if ini < fin:
        return ini <= now_min < fin
    return now_min >= ini or now_min < fin


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalizar_texto(texto: str) -> str:
    return re.sub(r"\s+", " ", (texto or "").strip()).lower()


def generar_hash_pregunta(producto: str, pregunta: str) -> str:
    clave = f"{normalizar_texto(producto)}|{normalizar_texto(pregunta)}"
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()[:16]


def limitar_tres_lineas(texto: str) -> str:
    lineas = [linea.strip() for linea in (texto or "").splitlines() if linea.strip()]
    if not lineas:
        return ""
    return "\n".join(lineas[:3])


# ---------------------------------------------------------------------------
# Cliente HTTP local hacia servidor FastAPI (solo librería estándar)
# ---------------------------------------------------------------------------


def api_get_json(path: str, timeout: int = 12) -> Any:
    url = f"{API_BASE_URL}{path}"
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def api_post_json(path: str, payload: Any, timeout: int = 12) -> dict[str, Any]:
    url = f"{API_BASE_URL}{path}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def api_get_preguntas(timeout: int = 15) -> list[dict[str, Any]]:
    data = api_get_json("/api/preguntas", timeout=timeout)
    return data if isinstance(data, list) else []


def obtener_config_activa() -> dict[str, Any]:
    """Lee la configuración viva del servidor FastAPI (o cae al archivo/.env local)."""
    try:
        cfg = api_get_json("/api/config/worker", timeout=5)
        if isinstance(cfg, dict):
            return cfg
    except Exception:
        pass

    if CONFIG_FALLBACK_PATH.exists():
        try:
            data = json.loads(CONFIG_FALLBACK_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    return {
        "cashea_email": os.getenv("CASHEA_EMAIL", "").strip(),
        "cashea_password": os.getenv("CASHEA_PASSWORD", "").strip(),
        "gemini_api_key": DEFAULT_GEMINI_API_KEY,
        "intervalo_segundos": DEFAULT_INTERVALO,
    }


def reportar_estado_bot(
    estado: str,
    mensaje: str,
    ultima_revision: str | None = None,
    forzar_revision: bool | None = None,
    notificar_alerta: bool = False,
) -> None:
    payload: dict[str, Any] = {
        "estado": estado,
        "mensaje": mensaje,
        "notificar_alerta": notificar_alerta,
    }
    if ultima_revision is not None:
        payload["ultima_revision"] = ultima_revision
    if forzar_revision is not None:
        payload["forzar_revision"] = forzar_revision
    try:
        api_post_json("/api/estado_bot", payload, timeout=5)
    except Exception:
        pass


def debe_forzar_revision() -> bool:
    try:
        st = api_get_json("/api/estado_bot", timeout=4)
        return isinstance(st, dict) and bool(st.get("forzar_revision"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Procesamiento con Google Gemini (google-genai)
# ---------------------------------------------------------------------------


def crear_cliente_gemini(api_key: str) -> genai.Client | None:
    key = (api_key or "").strip()
    if not key or key == "tu_api_key_de_gemini_aqui":
        return None
    try:
        return genai.Client(api_key=key)
    except Exception as exc:
        logger.error("No se pudo inicializar el cliente de Gemini: %s", exc)
        return None


def generar_borrador_gemini(
    cliente: genai.Client | None,
    producto: str,
    pregunta: str,
) -> tuple[str, str]:
    fallback_borrador = (
        "¡Hola! Gracias por tu consulta sobre este producto.\n"
        "Con gusto te ayudamos, por favor indícanos si deseas confirmar disponibilidad o algún detalle adicional.\n"
        "¡Quedamos atentos para asistirte con tu compra por Cashea!"
    )

    if cliente is None:
        return "otro", fallback_borrador

    prompt = (
        "Eres un asistente de ventas para un comercio en Cashea Merchants (Venezuela).\n"
        "Analiza la siguiente pregunta de un cliente y devuelve ÚNICAMENTE un JSON válido con:\n"
        '- "categoria": una de estas exactas -> "precio", "stock", "envio", "cuotas", "garantia", "otro".\n'
        '- "borrador": una respuesta comercial amable, corta y directa en español (máximo 3 líneas, sin markdown ni viñetas).\n'
        "No inventes precios, montos de inicial, cantidades de stock ni políticas específicas que no conozcas; "
        "si falta un dato exacto, redacta una respuesta cordial y útil fácil de completar por el vendedor.\n\n"
        f"Producto: {producto}\n"
        f"Pregunta del cliente: {pregunta}\n"
    )

    try:
        response = cliente.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=AnalisisPreguntaIA,
                temperature=0.35,
            ),
        )
        raw_text = (response.text or "").strip()
        parsed = json.loads(raw_text)
        categoria = str(parsed.get("categoria", "otro")).strip().lower()
        if categoria not in VALID_CATEGORIES:
            categoria = "otro"
        borrador = limitar_tres_lineas(str(parsed.get("borrador", "")).strip())
        if not borrador:
            borrador = fallback_borrador
        return categoria, borrador
    except Exception as exc:
        logger.error("Error consultando Gemini para '%s': %s", pregunta[:60], exc)
        return "otro", fallback_borrador


# ---------------------------------------------------------------------------
# Automatización DOM de Cashea Merchants con Playwright
# Selectores verificados en https://merchants.cashea.app/preguntas
# ---------------------------------------------------------------------------


JS_EXTRAER_PREGUNTAS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  const results = [];

  for (const row of rows) {
    // Solo filas reales con botón de acciones (ignora esqueletos de carga y estados vacíos)
    const actionsBtn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
    if (!actionsBtn) continue;

    const tds = row.querySelectorAll('td');
    if (tds.length < 3) continue;

    const testId = actionsBtn.getAttribute('data-testid') || '';
    const questionId = testId.startsWith('question-actions-')
      ? testId.slice('question-actions-'.length)
      : '';

    // Columna 1: Producto + SKU + Imagen
    const colProd = tds[0];
    const prodP = colProd.querySelector('p.luz-text-body-sb') || colProd.querySelector('p');
    const skuP = colProd.querySelector('p.luz-text-caption[data-color="secondary"]') || colProd.querySelectorAll('p')[1];
    const imgEl = colProd.querySelector('img');
    const imgAlt = imgEl?.getAttribute('alt') || '';
    const imagenUrl = imgEl?.getAttribute('src') || imgEl?.src || '';
    const producto = clean(prodP?.innerText || prodP?.textContent || imgAlt) || 'Producto Cashea';
    const sku = clean(skuP?.innerText || skuP?.textContent || '');

    // Columna 2: Pregunta del cliente + Nombre del cliente
    const colPreg = tds[1];
    const pregP = colPreg.querySelector('p.luz-text-body-sb') || colPreg.querySelector('p');
    const cliP = colPreg.querySelector('p.luz-text-caption') || colPreg.querySelectorAll('p')[1];
    const pregunta = clean(pregP?.innerText || pregP?.textContent || '');
    const cliente = clean(cliP?.innerText || cliP?.textContent || '');

    // Columna 3: Fecha relativa recibida
    const colFecha = tds[2];
    const fecha = clean(colFecha.innerText || colFecha.textContent || '') || 'Reciente';

    if (pregunta && pregunta.length >= 2) {
      results.push({
        question_id: questionId,
        producto,
        sku,
        cliente,
        imagen_url: imagenUrl,
        pregunta,
        fecha,
      });
    }
  }

  return results;
}
"""


JS_EXTRAER_RESPONDIDAS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  const results = [];

  for (const row of rows) {
    const tds = row.querySelectorAll('td');
    if (tds.length < 3) continue;
    const replyBlock = tds[1].querySelector('div.border-l-2');
    if (!replyBlock) continue;

    const actionsBtn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
    const testId = actionsBtn ? (actionsBtn.getAttribute('data-testid') || '') : '';
    const questionId = testId.startsWith('question-actions-')
      ? testId.slice('question-actions-'.length)
      : '';

    const colProd = tds[0];
    const prodP = colProd.querySelector('p.luz-text-body-sb') || colProd.querySelector('p');
    const skuP = colProd.querySelector('p.luz-text-caption[data-color="secondary"]') || colProd.querySelectorAll('p')[1];
    const imgEl = colProd.querySelector('img');
    const imagenUrl = imgEl?.getAttribute('src') || imgEl?.src || '';
    const producto = clean(prodP?.innerText || prodP?.textContent || imgEl?.getAttribute('alt') || '') || 'Producto Cashea';
    const sku = clean(skuP?.innerText || skuP?.textContent || '');

    const colPreg = tds[1];
    const pregP = colPreg.querySelector('p.luz-text-body-sb') || colPreg.querySelector('p');
    const pregunta = clean(pregP?.innerText || pregP?.textContent || '');
    const respP = replyBlock.querySelector('p.luz-text-caption[data-color="secondary"]') || replyBlock.querySelector('p');
    const respFechaEl = replyBlock.querySelector('span.luz-text-caption[data-color="disabled"]') || replyBlock.querySelector('span');
    const respuestaManual = clean(respP?.innerText || respP?.textContent || '');
    const respuestaFecha = clean(respFechaEl?.innerText || respFechaEl?.textContent || '');

    const fecha = clean(tds[2].innerText || tds[2].textContent || '') || '';

    if (pregunta && respuestaManual) {
      results.push({
        question_id: questionId,
        producto,
        sku,
        imagen_url: imagenUrl,
        pregunta,
        respuesta_manual: respuestaManual,
        respuesta_fecha: respuestaFecha,
        fecha,
      });
    }
  }
  return results;
}
"""


JS_BUSCAR_UUID_POR_PREGUNTA = r"""
({ preguntaObjetivo, productoObjetivo }) => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const targetQ = norm(preguntaObjetivo);
  const targetP = norm(productoObjetivo);
  if (!targetQ) return '';

  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  let bestId = '';
  let bestScore = -1;

  for (const row of rows) {
    const btn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
    if (!btn) continue;

    const tds = row.querySelectorAll('td');
    if (tds.length < 2) continue;

    const prodTxt = norm(tds[0].innerText || '');
    const pregTxt = norm(tds[1].innerText || '');

    if (pregTxt.includes(targetQ)) {
      let score = 1;
      if (targetP && prodTxt.includes(targetP)) score += 2;
      if (score > bestScore) {
        bestScore = score;
        const testId = btn.getAttribute('data-testid') || '';
        bestId = testId.startsWith('question-actions-')
          ? testId.slice('question-actions-'.length)
          : '';
      }
    }
  }

  return bestId;
}
"""


def pagina_requiere_login(page: Page) -> bool:
    url_actual = (page.url or "").lower()
    if any(token in url_actual for token in ("/login", "/signin", "/sign-in", "/auth")):
        return True
    try:
        tiene_password = page.locator("input#password, input[type='password']").first.is_visible(timeout=500)
        if tiene_password:
            return True
    except Exception:
        pass
    return False


def detectar_verificacion_humana(page: Page) -> str | None:
    """Detecta si hay un desafío CAPTCHA interactivo visible o un código OTP/2FA (nunca intenta resolverlo)."""
    try:
        info = page.evaluate(
            """() => {
            const isVis = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 20 && r.height > 20;
            };
            const captchaEl = Array.from(document.querySelectorAll(
                'iframe[title*="recaptcha challenge" i], iframe[src*="bframe"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], .h-captcha, .cf-turnstile'
            )).find(isVis);
            const otpEl = Array.from(document.querySelectorAll(
                'input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="code" i]'
            )).find(isVis);
            const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
            const otpText = bodyTxt.includes('código de verificación') || bodyTxt.includes('codigo de verificacion');
            return {
                captcha: Boolean(captchaEl),
                otp: Boolean(otpEl || otpText),
            };
        }"""
        )
        if info.get("captcha"):
            return "CAPTCHA"
        if info.get("otp"):
            return "2FA/OTP"
    except Exception:
        pass
    return None


def leer_error_login_en_pantalla(page: Page) -> str:
    """Extrae cualquier mensaje de error o toast visible en la pantalla de login de Cashea."""
    try:
        msg = page.evaluate(
            """() => {
            const sels = ['[role="alert"]', '[data-sonner-toast]', '.toast', '[class*="error" i]', '[class*="alert" i]'];
            for (const s of sels) {
                const els = Array.from(document.querySelectorAll(s));
                for (const el of els) {
                    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (t && t.length >= 4 && t.length <= 240) return t;
                }
            }
            return '';
        }"""
        )
        return str(msg or "").strip()
    except Exception:
        return ""


def intentar_login_con_credenciales(page: Page, cfg: dict[str, Any]) -> tuple[bool, str, str]:
    """
    Intenta iniciar sesión en https://merchants.cashea.app/login usando los selectores exactos
    (#email, #password, button[data-testid="submit"]).
    Nunca intenta resolver ni evadir CAPTCHAs o verificaciones 2FA.
    """
    email = (cfg.get("cashea_email") or "").strip()
    password = cfg.get("cashea_password") or ""

    if not email or not password:
        return (
            False,
            "requiere_login",
            "Ingresa tu usuario y contraseña de Cashea en Configuración (⚙️) del dashboard móvil.",
        )

    bloqueo = detectar_verificacion_humana(page)
    if bloqueo:
        return (
            False,
            "requiere_verificacion",
            f"Cashea solicita verificación humana ({bloqueo}). Completa el acceso con 'python bot_cashea.py --login'.",
        )

    logger.info("Intentando inicio de sesión con usuario configurado (%s)...", email)

    email_loc = page.locator("input#email, input[name='email'], input[type='email']").first
    pass_loc = page.locator("input#password, input[name='password'], input[type='password']").first
    submit_btn = page.locator("button[data-testid='submit'], button[type='submit']:has-text('Ingresar')").first

    if email_loc.count() == 0 or not email_loc.is_visible(timeout=5000):
        return (
            False,
            "requiere_login",
            "No se encontró el campo de correo (#email) en Cashea. Usa 'python bot_cashea.py --login'.",
        )

    email_loc.click()
    email_loc.fill(email)
    page.wait_for_timeout(250)

    if pass_loc.count() == 0 or not pass_loc.is_visible(timeout=5000):
        return (
            False,
            "requiere_login",
            "No apareció el campo de contraseña (#password) en Cashea. Usa 'python bot_cashea.py --login'.",
        )

    pass_loc.click()
    pass_loc.fill(password)
    page.wait_for_timeout(400)

    # Esperar a que el botón Ingresar deje de estar deshabilitado
    if submit_btn.count() > 0:
        try:
            submit_btn.wait_for(state="visible", timeout=3000)
            for _ in range(10):
                if submit_btn.is_enabled():
                    break
                page.wait_for_timeout(200)
            if submit_btn.is_enabled():
                submit_btn.click()
            else:
                pass_loc.press("Enter")
        except Exception:
            pass_loc.press("Enter")
    else:
        pass_loc.press("Enter")

    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(3500)

    bloqueo = detectar_verificacion_humana(page)
    if bloqueo:
        return (
            False,
            "requiere_verificacion",
            f"Cashea pidió verificación humana ({bloqueo}). Completa el acceso una vez con 'python bot_cashea.py --login'.",
        )

    if pagina_requiere_login(page):
        err_ui = leer_error_login_en_pantalla(page)
        if err_ui:
            return (
                False,
                "requiere_verificacion",
                f"Cashea rechazó el acceso en modo headless ({err_ui}). Inicia sesión una vez con 'python bot_cashea.py --login' para guardar las cookies.",
            )
        return (
            False,
            "requiere_verificacion",
            "Cashea usa reCAPTCHA Enterprise invisible en /login y suele bloquear inicios de sesión en modo headless. Ejecuta una vez 'python bot_cashea.py --login' para guardar tu sesión.",
        )

    # Navegar explícitamente a /preguntas
    if "preguntas" not in (page.url or "").lower():
        page.goto(CASHEA_URL, wait_until="domcontentloaded", timeout=35000)
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(2000)

    if pagina_requiere_login(page):
        return (
            False,
            "requiere_login",
            "La sesión no persistió al entrar en /preguntas. Revisa tus credenciales o usa '--login'.",
        )

    logger.info("Inicio de sesión exitoso en Cashea Merchants.")
    return True, "activo", "Sesión conectada y monitoreando preguntas."


def esperar_tabla_preguntas_lista(page: Page) -> None:
    """
    Asegura que la pestaña 'Pendientes' esté activa y espera a que desaparezcan
    las 10 filas skeleton iniciales y carguen las preguntas reales (o estado vacío).
    """
    # Seleccionar pestaña Pendientes si existe y no está activa
    tab_pending = page.locator("#questions-tab-pending").first
    try:
        if tab_pending.count() > 0 and tab_pending.is_visible(timeout=4000):
            if tab_pending.get_attribute("aria-selected") != "true":
                tab_pending.click()
                page.wait_for_timeout(800)
    except Exception:
        pass

    # Esperar hasta 12s a que aparezca al menos un botón de acciones real o termine la carga
    for _ in range(24):
        try:
            tiene_acciones = page.locator("table tbody tr button[aria-label='Acciones de la pregunta']").count() > 0
            if tiene_acciones:
                return
            # Verificar si el badge de pendientes indica 0 o ya no hay esqueletos (rows sin texto)
            estado_carga = page.evaluate(
                """() => {
                const badge = document.querySelector('[data-testid="questions-pending-badge"]');
                const badgeTxt = badge ? (badge.innerText || '').trim() : '';
                const rows = Array.from(document.querySelectorAll('table tbody tr'));
                const nonEmptyRows = rows.filter(r => (r.innerText || '').trim().length > 0).length;
                const hasSkeleton = rows.length > 0 && nonEmptyRows === 0;
                return { badgeTxt, rowCount: rows.length, nonEmptyRows, hasSkeleton };
            }"""
            )
            if estado_carga.get("badgeTxt") == "0":
                return
            if not estado_carga.get("hasSkeleton") and estado_carga.get("rowCount", 0) == 0:
                # Dar 1 segundo extra por si apenas monta la tabla
                page.wait_for_timeout(500)
        except Exception:
            pass
        page.wait_for_timeout(500)


def lanzar_contexto_persistente(
    playwright_instance: Any,
    headless: bool,
    maximizado: bool = False,
) -> BrowserContext:
    """Abre contexto persistente en ./sesion_cashea usando Chrome instalado (o Chromium como respaldo)."""
    SESION_DIR.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "user_data_dir": str(SESION_DIR),
        "headless": headless,
    }
    if maximizado and not headless:
        kwargs["no_viewport"] = True
        kwargs["args"] = ["--start-maximized"]
    else:
        kwargs["viewport"] = {"width": 1366, "height": 900}

    try:
        return playwright_instance.chromium.launch_persistent_context(channel="chrome", **kwargs)
    except Exception:
        return playwright_instance.chromium.launch_persistent_context(**kwargs)


def esperar_login_manual_en_ventana(page: Page) -> bool:
    """Espera sin cerrar la ventana hasta que el usuario inicie sesión manualmente en Cashea Merchants."""
    logger.info("Esperando inicio de sesión manual en la ventana de navegador abierta...")
    reportar_estado_bot(
        "requiere_login",
        "Inicia sesión manualmente en la ventana de Chrome abierta por el bot (no la cierres; al entrar sincronizará automáticamente).",
        ultima_revision=utc_now_iso(),
        forzar_revision=False,
    )
    try:
        page.bring_to_front()
    except Exception:
        pass

    while not page.is_closed():
        try:
            url_actual = (page.url or "").lower()
            if "merchants.cashea.app" in url_actual and not pagina_requiere_login(page):
                # Confirmar 2s después para evitar falsos positivos antes de redirecciones SPA
                page.wait_for_timeout(2000)
                if not pagina_requiere_login(page):
                    logger.info("Inicio de sesión manual detectado en %s. Manteniendo sesión abierta.", page.url)
                    return True
            page.wait_for_timeout(1000)
        except KeyboardInterrupt:
            raise
        except Exception:
            if page.is_closed():
                return False
            time.sleep(1.0)
    return False


def navegar_a_preguntas(page: Page, cfg: dict[str, Any], permitir_login_manual: bool = False) -> tuple[bool, str, str]:
    url_actual = (page.url or "").lower()
    if "merchants.cashea.app/preguntas" in url_actual and not pagina_requiere_login(page):
        logger.info("Actualizando %s ...", CASHEA_URL)
        page.reload(wait_until="domcontentloaded", timeout=45000)
    else:
        logger.info("Cargando %s ...", CASHEA_URL)
        page.goto(CASHEA_URL, wait_until="domcontentloaded", timeout=45000)

    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(3000)

    if pagina_requiere_login(page):
        if permitir_login_manual:
            logueado = esperar_login_manual_en_ventana(page)
            if not logueado:
                return False, "requiere_login", "Se cerró la ventana antes de completar el inicio de sesión manual."
        else:
            return (
                False,
                "requiere_login",
                "Sesión no iniciada. Inicia sesión manualmente en la ventana visible del bot.",
            )

    # Si aterrizamos en / en lugar de /preguntas, usar el enlace del sidebar o goto directo
    if "/preguntas" not in (page.url or "").lower():
        link = page.locator("a[href='/preguntas']").first
        if link.count() > 0 and link.is_visible(timeout=2000):
            link.click()
        else:
            page.goto(CASHEA_URL, wait_until="domcontentloaded", timeout=35000)
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except PlaywrightTimeoutError:
            pass

    esperar_tabla_preguntas_lista(page)
    if pagina_requiere_login(page):
        return False, "requiere_login", "Cashea redirigió a /login. Inicia sesión manualmente en la ventana del bot."
    logger.info("Página lista | URL=%s | Título=%s", page.url, page.title())
    return True, "activo", "Sesión activa en Cashea Merchants."


def cerrar_modal_respuesta_si_abierto(page: Page) -> None:
    try:
        cancel_btn = page.locator("button[data-testid='answer-question-cancel']").first
        if cancel_btn.count() > 0 and cancel_btn.is_visible(timeout=500):
            cancel_btn.click()
            page.wait_for_timeout(300)
            return
    except Exception:
        pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def publicar_respuesta_en_dom(page: Page, item: dict[str, Any]) -> bool:
    pregunta_texto = (item.get("pregunta") or "").strip()
    producto_texto = (item.get("producto") or "").strip()
    respuesta_texto = (item.get("respuesta_manual") or "").strip()[:500]
    question_id = (item.get("question_id") or "").strip()

    if not pregunta_texto or not respuesta_texto:
        logger.warning("Item %s incompleto para publicación; se omite.", item.get("hash"))
        return False

    esperar_tabla_preguntas_lista(page)

    # 1. Localizar botón de tres puntos (por UUID exacto o buscando por texto de la pregunta)
    actions_btn = None
    if question_id:
        candidate = page.locator(f"button[data-testid='question-actions-{question_id}']").first
        if candidate.count() > 0 and candidate.is_visible(timeout=2000):
            actions_btn = candidate

    if actions_btn is None:
        found_uuid = page.evaluate(
            JS_BUSCAR_UUID_POR_PREGUNTA,
            {"preguntaObjetivo": pregunta_texto, "productoObjetivo": producto_texto},
        )
        if found_uuid:
            question_id = found_uuid
            actions_btn = page.locator(f"button[data-testid='question-actions-{question_id}']").first

    if actions_btn is None or actions_btn.count() == 0:
        logger.warning(
            "No se encontró en la tabla de Pendientes la pregunta %s ('%s'). Puede que ya haya sido respondida.",
            item.get("hash"),
            pregunta_texto[:60],
        )
        return False

    try:
        actions_btn.scroll_into_view_if_needed(timeout=5000)
        actions_btn.click(timeout=10000)
        page.wait_for_timeout(500)

        # 2. Hacer clic en 'Responder' dentro del menú desplegable Radix
        answer_item = (
            page.locator(f"[data-testid='question-answer-{question_id}']").first
            if question_id
            else page.locator("[role='menu'] [role='menuitem']:has-text('Responder')").first
        )
        if answer_item.count() == 0 or not answer_item.is_visible(timeout=3000):
            answer_item = page.locator("[role='menuitem']:has-text('Responder')").first

        answer_item.click(timeout=10000)

        # 3. Esperar modal y textarea exacto (evita el textarea oculto de Intercom)
        textarea = page.locator("textarea[data-testid='answer-question-textarea'], #answer-question-textarea").first
        textarea.wait_for(state="visible", timeout=8000)
        textarea.click()
        textarea.fill(respuesta_texto)
        page.wait_for_timeout(300)

        # 4. Esperar a que el botón submit ('Responder') se habilite y hacer clic
        submit_btn = page.locator("button[data-testid='answer-question-submit']").first
        submit_btn.wait_for(state="visible", timeout=5000)
        for _ in range(15):
            if submit_btn.is_enabled():
                break
            page.wait_for_timeout(200)

        if not submit_btn.is_enabled():
            logger.error("El botón 'Responder' del modal siguió deshabilitado para %s.", item.get("hash"))
            cerrar_modal_respuesta_si_abierto(page)
            return False

        submit_btn.click(timeout=10000)

        # 5. Esperar a que el modal se cierre confirmando el envío
        try:
            textarea.wait_for(state="hidden", timeout=12000)
        except PlaywrightTimeoutError:
            logger.warning("El modal de respuesta tardó en cerrarse para %s; verificando...", item.get("hash"))
            page.wait_for_timeout(2000)
            if textarea.is_visible(timeout=500):
                cerrar_modal_respuesta_si_abierto(page)
                return False

        logger.info("Respuesta enviada en Cashea para pregunta %s (UUID=%s).", item.get("hash"), question_id)
        return True
    except Exception:
        cerrar_modal_respuesta_si_abierto(page)
        raise


def reportar_pregunta_en_dom(page: Page, item: dict[str, Any]) -> bool:
    pregunta_texto = (item.get("pregunta") or "").strip()
    producto_texto = (item.get("producto") or "").strip()
    motivo = (item.get("reporte_motivo") or "Otro").strip()
    detalle = (item.get("reporte_detalle") or "").strip()[:500]
    question_id = (item.get("question_id") or "").strip()

    if not pregunta_texto:
        return False

    esperar_tabla_preguntas_lista(page)

    actions_btn = None
    if question_id:
        candidate = page.locator(f"button[data-testid='question-actions-{question_id}']").first
        if candidate.count() > 0 and candidate.is_visible(timeout=2000):
            actions_btn = candidate

    if actions_btn is None:
        found_uuid = page.evaluate(
            JS_BUSCAR_UUID_POR_PREGUNTA,
            {"preguntaObjetivo": pregunta_texto, "productoObjetivo": producto_texto},
        )
        if found_uuid:
            question_id = found_uuid
            actions_btn = page.locator(f"button[data-testid='question-actions-{question_id}']").first

    if actions_btn is None or actions_btn.count() == 0:
        logger.warning("No se encontró en Pendientes la pregunta %s para reportar.", item.get("hash"))
        return False

    try:
        actions_btn.scroll_into_view_if_needed(timeout=5000)
        actions_btn.click(timeout=10000)
        page.wait_for_timeout(500)

        report_item = (
            page.locator(f"[data-testid='question-report-{question_id}']").first
            if question_id
            else page.locator("[role='menu'] [role='menuitem']:has-text('Reportar')").first
        )
        if report_item.count() == 0 or not report_item.is_visible(timeout=3000):
            report_item = page.locator("[role='menuitem']:has-text('Reportar')").first
        report_item.click(timeout=10000)
        page.wait_for_timeout(600)

        # Seleccionar motivo (select nativo o combobox Radix)
        select_el = page.locator("select").first
        if select_el.count() > 0 and select_el.is_visible(timeout=1500):
            try:
                select_el.select_option(label=motivo)
            except Exception:
                select_el.select_option(index=1)
        else:
            combo = page.locator("button[role='combobox']").first
            if combo.count() > 0 and combo.is_visible(timeout=2000):
                combo.click()
                page.wait_for_timeout(400)
                opt = page.locator(f"[role='option']:has-text('{motivo}')").first
                if opt.count() > 0:
                    opt.click()

        if detalle:
            ta = page.locator("textarea:visible").first
            if ta.count() > 0:
                ta.fill(detalle)

        submit_btn = page.locator("button:has-text('Reportar y eliminar de pendientes')").first
        submit_btn.wait_for(state="visible", timeout=5000)
        for _ in range(15):
            if submit_btn.is_enabled():
                break
            page.wait_for_timeout(200)
        if not submit_btn.is_enabled():
            page.keyboard.press("Escape")
            return False

        submit_btn.click(timeout=10000)
        page.wait_for_timeout(1800)
        logger.info("Pregunta %s reportada en Cashea (motivo=%s).", item.get("hash"), motivo)
        return True
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        raise


def paso_publicar_pendientes(page: Page) -> list[dict[str, Any]]:
    try:
        preguntas = api_get_preguntas()
    except Exception as exc:
        logger.error("No se pudo consultar GET /api/preguntas: %s", exc)
        return []

    listas = [
        p
        for p in preguntas
        if isinstance(p, dict)
        and p.get("estado") == "lista_para_enviar"
        and (p.get("respuesta_manual") or "").strip()
    ]
    a_reportar = [
        p
        for p in preguntas
        if isinstance(p, dict)
        and p.get("estado") == "lista_para_reportar"
    ]

    if not listas and not a_reportar:
        return preguntas

    if listas:
        logger.info("Se encontraron %d respuesta(s) listas para publicar en Cashea.", len(listas))
        for item in listas:
            hash_id = item.get("hash", "")
            try:
                publicada = publicar_respuesta_en_dom(page, item)
                if publicada:
                    api_post_json("/api/marcar_publicada", {"hash": hash_id})
                    logger.info("Marcada como publicada en backend: %s", hash_id)
                    page.wait_for_timeout(1200)
            except Exception as exc:
                logger.error("Error al publicar respuesta %s: %s", hash_id, exc)

    if a_reportar:
        logger.info("Se encontraron %d pregunta(s) listas para reportar en Cashea.", len(a_reportar))
        for item in a_reportar:
            hash_id = item.get("hash", "")
            try:
                reportada = reportar_pregunta_en_dom(page, item)
                if reportada:
                    api_post_json("/api/marcar_reportada", {"hash": hash_id})
                    logger.info("Marcada como reportada en backend: %s", hash_id)
                    page.wait_for_timeout(1200)
            except Exception as exc:
                logger.error("Error al reportar pregunta %s: %s", hash_id, exc)

    try:
        return api_get_preguntas()
    except Exception:
        return preguntas


def obtener_ficha_producto_desde_dom(page: Page, question_id: str) -> dict[str, str]:
    """
    Abre 'Ver producto' en modo solo lectura para una pregunta nueva, extrae la URL exacta
    (/inventory/product/<uuid>), precio, stock, cuotas y descripción, y regresa a /preguntas.
    """
    info = {
        "producto_url": "",
        "producto_precio": "",
        "producto_stock": "",
        "producto_cuotas": "",
        "producto_descripcion": "",
    }
    if not question_id:
        return info

    try:
        actions_btn = page.locator(f"button[data-testid='question-actions-{question_id}']").first
        if actions_btn.count() == 0 or not actions_btn.is_visible(timeout=2000):
            return info

        actions_btn.click(timeout=5000)
        page.wait_for_timeout(350)
        view_item = page.locator(f"[data-testid='question-view-product-{question_id}']").first
        if view_item.count() == 0 or not view_item.is_visible(timeout=2500):
            page.keyboard.press("Escape")
            return info

        view_item.click(timeout=5000)
        page.wait_for_url("**/inventory/product/**", timeout=10000)
        page.wait_for_timeout(1500)

        info["producto_url"] = page.url

        # Extraer datos comerciales visibles en pestaña Comercial
        comercial = page.evaluate(
            """() => {
            const txt = (document.body ? document.body.innerText : '') || '';
            const stockMatch = txt.match(/(\\d+\\s+unidades?\\s+disponibles?)/i);
            const priceMatch = txt.match(/Precio[\\s\\S]{0,40}?(\\$\\s*[\\d.,]+)/i);
            const cuotasMatch = txt.match(/(Modo\\s+\\d+\\s+cuotas|hasta\\s+\\d+\\s+cuotas[^.\\n]*)/i);
            return {
                stock: stockMatch ? stockMatch[1].trim() : '',
                precio: priceMatch ? priceMatch[1].replace(/\\s+/g, '') : '',
                cuotas: cuotasMatch ? cuotasMatch[1].trim() : '',
            };
        }"""
        )
        info["producto_stock"] = str(comercial.get("stock") or "")
        info["producto_precio"] = str(comercial.get("precio") or "")
        info["producto_cuotas"] = str(comercial.get("cuotas") or "")

        # Opcionalmente leer descripción en la pestaña Publicación
        tab_pub = page.locator("button:has-text('Publicación'), [role='tab']:has-text('Publicación')").first
        if tab_pub.count() > 0 and tab_pub.is_visible(timeout=1500):
            tab_pub.click()
            page.wait_for_timeout(700)
            desc = page.evaluate(
                """() => {
                const txt = (document.body ? document.body.innerText : '') || '';
                const m = txt.match(/Descripci[oó]n\\s*\\n+([^\\n]{10,500})/i);
                return m ? m[1].trim() : '';
            }"""
            )
            info["producto_descripcion"] = str(desc or "")[:450]
    except Exception as exc:
        logger.debug("No se pudo leer ficha ampliada para %s: %s", question_id, exc)
    finally:
        try:
            if "/preguntas" not in (page.url or "").lower():
                page.goto(CASHEA_URL, wait_until="domcontentloaded", timeout=30000)
                esperar_tabla_preguntas_lista(page)
        except Exception:
            pass

    return info


def paso_sincronizar_respondidas(page: Page, preguntas_existentes: list[dict[str, Any]]) -> None:
    """Sincroniza silenciosamente las últimas preguntas ya respondidas desde la pestaña Respondidas."""
    tab_ans = page.locator("#questions-tab-answered").first
    tab_pen = page.locator("#questions-tab-pending").first
    try:
        if tab_ans.count() == 0 or not tab_ans.is_visible(timeout=2000):
            return
        tab_ans.click()
        page.wait_for_timeout(1600)
        respondidas = page.evaluate(JS_EXTRAER_RESPONDIDAS)
        if isinstance(respondidas, list) and respondidas:
            hashes_existentes = {p.get("hash") for p in preguntas_existentes if isinstance(p, dict)}
            lote = []
            for r in respondidas:
                h = generar_hash_pregunta(r.get("producto", ""), r.get("pregunta", ""))
                if h in hashes_existentes:
                    continue
                lote.append(
                    {
                        "hash": h,
                        "question_id": str(r.get("question_id") or "").strip(),
                        "producto": str(r.get("producto") or "Producto Cashea").strip(),
                        "sku": str(r.get("sku") or "").strip(),
                        "cliente": "",
                        "imagen_url": str(r.get("imagen_url") or "").strip(),
                        "pregunta": str(r.get("pregunta") or "").strip(),
                        "fecha": str(r.get("fecha") or "").strip(),
                        "categoria": "otro",
                        "borrador_ia": "",
                        "respuesta_manual": str(r.get("respuesta_manual") or "").strip(),
                        "respuesta_fecha": str(r.get("respuesta_fecha") or "").strip(),
                        "estado": "publicada",
                    }
                )
            if lote:
                api_post_json("/api/nuevas", lote)
    except Exception as exc:
        logger.debug("No se pudieron leer preguntas respondidas: %s", exc)
    finally:
        try:
            if tab_pen.count() > 0 and tab_pen.is_visible(timeout=2000):
                tab_pen.click()
                page.wait_for_timeout(800)
        except Exception:
            pass


def paso_extraer_y_sincronizar(
    page: Page,
    cliente_gemini: genai.Client | None,
    preguntas_existentes: list[dict[str, Any]],
) -> int:
    hashes_existentes = {
        p.get("hash") for p in preguntas_existentes if isinstance(p, dict) and p.get("hash")
    }
    uuids_existentes = {
        p.get("question_id") for p in preguntas_existentes if isinstance(p, dict) and p.get("question_id")
    }

    esperar_tabla_preguntas_lista(page)

    try:
        extraidas = page.evaluate(JS_EXTRAER_PREGUNTAS)
    except Exception as exc:
        logger.error("Error extrayendo preguntas del DOM de Cashea: %s", exc)
        return 0

    if not isinstance(extraidas, list) or not extraidas:
        logger.info("No se detectaron preguntas pendientes en la tabla de Cashea.")
        return 0

    logger.info("Preguntas pendientes detectadas en tabla: %d", len(extraidas))

    lote_nuevo: list[dict[str, Any]] = []
    hashes_lote: set[str] = set()

    for raw in extraidas:
        question_id = str(raw.get("question_id") or "").strip()
        producto = str(raw.get("producto") or "Producto Cashea").strip()
        sku = str(raw.get("sku") or "").strip()
        cliente = str(raw.get("cliente") or "").strip()
        imagen_url = str(raw.get("imagen_url") or "").strip()
        pregunta = str(raw.get("pregunta") or "").strip()
        fecha = str(raw.get("fecha") or "Reciente").strip()
        if not pregunta:
            continue

        h = generar_hash_pregunta(producto, pregunta)
        if h in hashes_existentes or h in hashes_lote or (question_id and question_id in uuids_existentes):
            continue

        hashes_lote.add(h)
        logger.info("Nueva pregunta detectada [%s] (%s | SKU %s): %s", h, producto[:40], sku, pregunta[:70])

        ficha = obtener_ficha_producto_desde_dom(page, question_id)
        contexto_prod = producto
        extras = [x for x in (ficha["producto_precio"], ficha["producto_stock"], ficha["producto_cuotas"]) if x]
        if extras:
            contexto_prod = f"{producto} ({' | '.join(extras)})"
        if ficha["producto_descripcion"]:
            contexto_prod += f" — {ficha['producto_descripcion'][:260]}"

        categoria, borrador = generar_borrador_gemini(cliente_gemini, contexto_prod, pregunta)
        lote_nuevo.append(
            {
                "hash": h,
                "question_id": question_id,
                "producto": producto,
                "sku": sku,
                "cliente": cliente,
                "imagen_url": imagen_url,
                "producto_url": ficha["producto_url"],
                "producto_precio": ficha["producto_precio"],
                "producto_stock": ficha["producto_stock"],
                "producto_cuotas": ficha["producto_cuotas"],
                "producto_descripcion": ficha["producto_descripcion"],
                "pregunta": pregunta,
                "fecha": fecha,
                "categoria": categoria,
                "borrador_ia": borrador,
                "estado": "pendiente",
                "respuesta_manual": "",
            }
        )

    if not lote_nuevo:
        logger.info("Sin preguntas nuevas por sincronizar.")
        return 0

    try:
        res = api_post_json("/api/nuevas", lote_nuevo)
        insertadas = int(res.get("insertadas") or 0)
        logger.info(
            "Sincronización completada: insertadas=%s, duplicadas=%s, total=%s",
            insertadas,
            res.get("duplicadas"),
            res.get("total"),
        )
        return insertadas
    except urllib.error.URLError as exc:
        logger.error("No se pudo conectar con %s/api/nuevas: %s", API_BASE_URL, exc)
    except Exception as exc:
        logger.error("Error enviando preguntas nuevas al servidor: %s", exc)
    return 0


# ---------------------------------------------------------------------------
# Modos de ejecución: --setup, --login y worker continuo
# ---------------------------------------------------------------------------


def ejecutar_setup_interactivo() -> None:
    print("\n=== Configuración de Cashea Merchants Bot ===")
    print("Estos datos se guardan localmente para manejar todo desde cualquier móvil.\n")
    email = input("Correo de Cashea Merchants: ").strip()
    password = getpass.getpass("Contraseña de Cashea Merchants (oculta): ")
    gemini_key = getpass.getpass("GEMINI_API_KEY (opcional, Enter para omitir): ").strip()
    ntfy_topic = input("Tema de ntfy.sh para notificaciones al móvil (opcional, ej: cashea-tienda-123): ").strip()

    payload: dict[str, Any] = {
        "cashea_email": email,
        "cashea_password": password,
    }
    if gemini_key:
        payload["gemini_api_key"] = gemini_key
    if ntfy_topic:
        payload["ntfy_topic"] = ntfy_topic

    try:
        api_post_json("/api/config", payload)
        print("\nConfiguración guardada en el servidor FastAPI.")
    except Exception:
        # Guardar directo en config_cashea.json si el servidor aún no está encendido
        actual = obtener_config_activa()
        actual.update({k: v for k, v in payload.items() if v != ""})
        CONFIG_FALLBACK_PATH.write_text(json.dumps(actual, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nConfiguración guardada localmente en {CONFIG_FALLBACK_PATH}.")


def ejecutar_modo_login() -> None:
    SESION_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("Abriendo navegador en modo inicio de sesión. Carpeta de sesión: %s", SESION_DIR)
    logger.info("Inicia sesión manualmente en Cashea Merchants y CIERRA la ventana del navegador al terminar.")

    with sync_playwright() as p:
        context = lanzar_contexto_persistente(p, headless=False, maximizado=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.bring_to_front()
            page.goto(CASHEA_URL, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeoutError:
                pass
            page.wait_for_timeout(3000)

            sesion_guardada_avisada = False
            while len(context.pages) > 0:
                try:
                    actual = context.pages[0]
                    url_actual = (actual.url or "").lower()
                    if (
                        not sesion_guardada_avisada
                        and "merchants.cashea.app" in url_actual
                        and not pagina_requiere_login(actual)
                    ):
                        logger.info("Inicio de sesión detectado en %s. Ya puedes cerrar la ventana del navegador.", actual.url)
                        sesion_guardada_avisada = True
                    actual.wait_for_timeout(1000)
                except Exception:
                    break
        finally:
            try:
                context.close()
            except Exception:
                pass

    logger.info("Ventana cerrada. La sesión ha sido guardada en: %s", SESION_DIR)


def abrir_contexto_worker(playwright_instance: Any, headless: bool) -> tuple[BrowserContext, Page]:
    context = lanzar_contexto_persistente(playwright_instance, headless=headless, maximizado=not headless)
    page = context.pages[0] if context.pages else context.new_page()
    return context, page


def esperar_siguiente_ciclo(segundos: int) -> None:
    """Espera en intervalos cortos de 3s para reaccionar casi al instante cuando el móvil pide revisar."""
    fin = time.monotonic() + max(5, segundos)
    while time.monotonic() < fin:
        if debe_forzar_revision():
            logger.info("Revisión inmediata solicitada desde el dashboard móvil.")
            return
        restante = fin - time.monotonic()
        time.sleep(min(3.0, max(0.2, restante)))


def ejecutar_worker(solo_un_ciclo: bool = False, headless: bool = True) -> None:
    ultimo_gemini_key = ""
    cliente_gemini: genai.Client | None = None
    ultimo_estado_alertado = ""

    # Si se ejecuta en terminal interactiva sin credenciales configuradas, pedirlas al iniciar
    cfg_inicial = obtener_config_activa()
    if (
        sys.stdin.isatty()
        and not (cfg_inicial.get("cashea_email") or "").strip()
        and not SESION_DIR.exists()
    ):
        ejecutar_setup_interactivo()

    logger.info(
        "Iniciando bot Cashea Merchants | API=%s | Modelo=%s | Headless=%s",
        API_BASE_URL,
        GEMINI_MODEL,
        headless,
    )
    reportar_estado_bot("iniciando", "Bot iniciado, conectando con Cashea Merchants...", forzar_revision=False)

    with sync_playwright() as p:
        context: BrowserContext | None = None
        page: Page | None = None

        try:
            while True:
                inicio_ciclo = time.monotonic()
                cfg = obtener_config_activa()
                intervalo = max(15, int(cfg.get("intervalo_segundos") or DEFAULT_INTERVALO))
                horario_inicio = str(cfg.get("horario_inicio") or "08:00")
                horario_fin = str(cfg.get("horario_fin") or "00:00")
                gemini_key = (cfg.get("gemini_api_key") or "").strip()

                if not solo_un_ciclo and not debe_forzar_revision() and not esta_en_horario_activo(horario_inicio, horario_fin):
                    reportar_estado_bot(
                        "en_pausa_horario",
                        f"En pausa fuera de horario (refresco activo de {horario_inicio} a {horario_fin}).",
                        forzar_revision=False,
                    )
                    esperar_siguiente_ciclo(60)
                    continue

                if gemini_key != ultimo_gemini_key:
                    ultimo_gemini_key = gemini_key
                    cliente_gemini = crear_cliente_gemini(gemini_key)
                    if cliente_gemini is None:
                        logger.warning(
                            "GEMINI_API_KEY no configurada. Puedes agregarla en ⚙️ Configuración del dashboard móvil."
                        )
                    else:
                        logger.info("Cliente Gemini inicializado correctamente (%s).", GEMINI_MODEL)

                # Consumir bandera de revisión forzada
                reportar_estado_bot("revisando", "Revisando preguntas en Cashea Merchants...", forzar_revision=False)

                try:
                    if context is None or page is None or page.is_closed():
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass
                        context, page = abrir_contexto_worker(p, headless=headless)

                    sesion_valida, estado_nav, mensaje_nav = navegar_a_preguntas(
                        page, cfg, permitir_login_manual=not headless
                    )

                    # Si arrancó en headless y requiere login, cambiar automáticamente a ventana visible
                    # para que el usuario inicie sesión manualmente una vez y el bot mantenga esa sesión abierta.
                    if not sesion_valida and headless and not solo_un_ciclo and estado_nav == "requiere_login":
                        logger.info("Se requiere inicio de sesión manual. Abriendo ventana visible persistente...")
                        try:
                            context.close()
                        except Exception:
                            pass
                        headless = False
                        context, page = abrir_contexto_worker(p, headless=False)
                        sesion_valida, estado_nav, mensaje_nav = navegar_a_preguntas(
                            page, cfg, permitir_login_manual=True
                        )

                    if sesion_valida:
                        existentes = paso_publicar_pendientes(page)
                        nuevas_count = paso_extraer_y_sincronizar(page, cliente_gemini, existentes)
                        paso_sincronizar_respondidas(page, existentes)
                        resumen = (
                            f"Conectado (sesión persistente) · {nuevas_count} nueva(s) pregunta(s) en el último ciclo."
                            if nuevas_count > 0
                            else "Conectado (sesión persistente) · Monitoreando preguntas en Cashea Merchants."
                        )
                        reportar_estado_bot("activo", resumen, ultima_revision=utc_now_iso(), forzar_revision=False)
                        ultimo_estado_alertado = ""
                    else:
                        debe_notificar = estado_nav != ultimo_estado_alertado and estado_nav in (
                            "requiere_verificacion",
                            "requiere_login",
                        )
                        if debe_notificar:
                            ultimo_estado_alertado = estado_nav
                        logger.warning("[%s] %s", estado_nav, mensaje_nav)
                        reportar_estado_bot(
                            estado_nav,
                            mensaje_nav,
                            ultima_revision=utc_now_iso(),
                            forzar_revision=False,
                            notificar_alerta=debe_notificar,
                        )
                except KeyboardInterrupt:
                    raise
                except PlaywrightTimeoutError as exc:
                    logger.error("Timeout de Playwright en este ciclo: %s", exc)
                    reportar_estado_bot("error", f"Timeout conectando con Cashea: {exc}", ultima_revision=utc_now_iso())
                except Exception as exc:
                    logger.exception("Error inesperado en ciclo del bot (se reintentará): %s", exc)
                    reportar_estado_bot("error", f"Error en ciclo del bot: {exc}", ultima_revision=utc_now_iso())
                    if context is not None:
                        try:
                            context.close()
                        except Exception:
                            pass
                    context = None
                    page = None

                if solo_un_ciclo:
                    logger.info("Modo --once finalizado.")
                    break

                transcurrido = time.monotonic() - inicio_ciclo
                espera = max(5, int(intervalo - transcurrido))
                logger.info("Ciclo completado. Próxima revisión en %d segundos...", espera)
                esperar_siguiente_ciclo(espera)
        except KeyboardInterrupt:
            logger.info("Bot detenido por el usuario (Ctrl+C).")
            reportar_estado_bot("detenido", "Bot detenido manualmente.")
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Worker Playwright + Gemini para automatizar preguntas en Cashea Merchants."
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Abre Chromium visible para iniciar sesión manualmente y guardar cookies en ./sesion_cashea.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Solicita por consola tu usuario/clave de Cashea, GEMINI_API_KEY y tema de notificaciones.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Ejecuta un único ciclo de sincronización/publicación y finaliza.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Ejecuta el worker con navegador visible (útil para depuración).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.setup:
        ejecutar_setup_interactivo()
    elif args.login:
        ejecutar_modo_login()
    else:
        ejecutar_worker(solo_un_ciclo=args.once, headless=not args.headed)


if __name__ == "__main__":
    main()
