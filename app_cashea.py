from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn
import webview

BASE_DIR = Path(__file__).resolve().parent
WEBVIEW_STORAGE = BASE_DIR / "sesion_webview2"
API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
CASHEA_PREGUNTAS_URL = "https://merchants.cashea.app/preguntas"
CASHEA_LOGIN_URL = "https://merchants.cashea.app/login"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("app_cashea")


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


def esta_en_horario_activo(inicio_str: str = "08:00", fin_str: str = "00:00", ahora: datetime | None = None) -> bool:
    """True si la hora local actual está dentro del rango activo (por defecto 08:00 a 00:00 / 8am-12am)."""
    now_dt = ahora or datetime.now()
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


def generar_hash(producto: str, pregunta: str) -> str:
    clave = f"{normalizar_texto(producto)}|{normalizar_texto(pregunta)}"
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()[:16]


def puerto_en_uso(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def asegurar_servidor_local() -> None:
    """Inicia servidor.py en segundo plano dentro del mismo proceso si el puerto 8000 no está ocupado."""
    if puerto_en_uso("127.0.0.1", 8000):
        logger.info("Servidor FastAPI ya activo en http://127.0.0.1:8000.")
        return

    import servidor  # noqa: WPS433

    def _run_uvicorn() -> None:
        servidor.asegurar_db()
        uvicorn.run(servidor.app, host="0.0.0.0", port=8000, log_level="warning")

    t = threading.Thread(target=_run_uvicorn, daemon=True)
    t.start()

    for _ in range(40):
        if puerto_en_uso("127.0.0.1", 8000):
            logger.info("Servidor FastAPI iniciado en http://0.0.0.0:8000.")
            return
        time.sleep(0.15)
    logger.warning("El servidor FastAPI tardó en responder en el puerto 8000.")


# ---------------------------------------------------------------------------
# Cliente HTTP local
# ---------------------------------------------------------------------------


def api_get(path: str, timeout: int = 8) -> Any:
    req = urllib.request.Request(f"{API_BASE_URL}{path}", method="GET", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def api_post(path: str, payload: Any, timeout: int = 12) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{API_BASE_URL}{path}",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def reportar_estado(
    estado: str,
    mensaje: str,
    forzar_revision: bool = False,
    cambiar_cuenta_pendiente: bool | None = None,
    comercio_actual: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "estado": estado,
        "mensaje": mensaje,
        "ultima_revision": utc_now_iso(),
        "forzar_revision": forzar_revision,
    }
    if cambiar_cuenta_pendiente is not None:
        payload["cambiar_cuenta_pendiente"] = cambiar_cuenta_pendiente
    if comercio_actual is not None:
        payload["comercio_actual"] = comercio_actual
    try:
        api_post("/api/estado_bot", payload, timeout=5)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Scripts JS ejecutados dentro del WebView2 nativo de Cashea
# ---------------------------------------------------------------------------


JS_EXTRACT_MERCHANT_NAME = r"""
(() => {
  const sidebar = document.querySelector('#sidebar');
  if (!sidebar) return '';
  const buttons = Array.from(sidebar.querySelectorAll('button'));
  for (let i = buttons.length - 1; i >= 0; i--) {
    const lines = (buttons[i].innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (lines.length >= 1 && !/^(tienda online|ayuda|mi negocio|órdenes|ordenes|reportes)$/i.test(lines[0])) {
      return lines[0];
    }
  }
  return '';
})()
"""

JS_CLEAR_BROWSER_STORAGE = r"""
(() => {
  try { localStorage.clear(); } catch (_) {}
  try { sessionStorage.clear(); } catch (_) {}
  return true;
})()
"""


JS_CHECK_LOGIN_STATE = r"""
(() => {
  const url = (location.href || '').toLowerCase();
  const hasPass = Boolean(document.querySelector('input#password, input[type="password"]'));
  const onLogin = url.includes('/login') || url.includes('/signin') || url.includes('/auth') || hasPass;
  const onCashea = url.includes('merchants.cashea.app');
  return { url: location.href, onCashea, onLogin };
})()
"""

JS_SELECT_TAB_PENDING = r"""
(() => {
  const tab = document.querySelector('#questions-tab-pending');
  if (tab && tab.getAttribute('aria-selected') !== 'true') {
    tab.click();
    return true;
  }
  return false;
})()
"""

JS_SELECT_TAB_ANSWERED = r"""
(() => {
  const tab = document.querySelector('#questions-tab-answered');
  if (tab && tab.getAttribute('aria-selected') !== 'true') {
    tab.click();
    return true;
  }
  return false;
})()
"""

JS_TABLE_READY = r"""
(() => {
  const hasActions = Boolean(document.querySelector('table tbody tr button[aria-label="Acciones de la pregunta"]'));
  if (hasActions) return { ready: true, pendingCount: document.querySelectorAll('table tbody tr button[aria-label="Acciones de la pregunta"]').length };
  const badge = document.querySelector('[data-testid="questions-pending-badge"]');
  if (badge && (badge.innerText || '').trim() === '0') return { ready: true, pendingCount: 0 };
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  const nonEmpty = rows.filter(r => (r.innerText || '').trim().length > 0).length;
  const hasSkeleton = rows.length > 0 && nonEmpty === 0;
  return { ready: !hasSkeleton && rows.length === 0, pendingCount: 0 };
})()
"""

JS_EXTRACT_PENDING = r"""
(() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  const out = [];
  for (const row of rows) {
    const btn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
    if (!btn) continue;
    const tds = row.querySelectorAll('td');
    if (tds.length < 3) continue;

    const tid = btn.getAttribute('data-testid') || '';
    const qid = tid.startsWith('question-actions-') ? tid.slice('question-actions-'.length) : '';

    const colProd = tds[0];
    const prodP = colProd.querySelector('p.luz-text-body-sb') || colProd.querySelector('p');
    const skuP = colProd.querySelector('p.luz-text-caption[data-color="secondary"]') || colProd.querySelectorAll('p')[1];
    const imgEl = colProd.querySelector('img');
    const imagen_url = imgEl?.getAttribute('src') || imgEl?.src || '';
    const producto = clean(prodP?.innerText || prodP?.textContent || imgEl?.getAttribute('alt') || '') || 'Producto Cashea';
    const sku = clean(skuP?.innerText || skuP?.textContent || '');

    const colPreg = tds[1];
    const pregP = colPreg.querySelector('p.luz-text-body-sb') || colPreg.querySelector('p');
    const cliP = colPreg.querySelector('p.luz-text-caption') || colPreg.querySelectorAll('p')[1];
    const pregunta = clean(pregP?.innerText || pregP?.textContent || '');
    const cliente = clean(cliP?.innerText || cliP?.textContent || '');
    const fecha = clean(tds[2].innerText || tds[2].textContent || '') || 'Reciente';

    if (pregunta.length >= 2) {
      out.push({ question_id: qid, producto, sku, cliente, imagen_url, pregunta, fecha });
    }
  }
  return out;
})()
"""

JS_EXTRACT_ANSWERED = r"""
(() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  const out = [];
  for (const row of rows) {
    const tds = row.querySelectorAll('td');
    if (tds.length < 3) continue;
    const replyBlock = tds[1].querySelector('div.border-l-2');
    if (!replyBlock) continue;

    const btn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
    const tid = btn ? (btn.getAttribute('data-testid') || '') : '';
    const qid = tid.startsWith('question-actions-') ? tid.slice('question-actions-'.length) : '';

    const colProd = tds[0];
    const prodP = colProd.querySelector('p.luz-text-body-sb') || colProd.querySelector('p');
    const skuP = colProd.querySelector('p.luz-text-caption[data-color="secondary"]') || colProd.querySelectorAll('p')[1];
    const imgEl = colProd.querySelector('img');
    const imagen_url = imgEl?.getAttribute('src') || imgEl?.src || '';
    const producto = clean(prodP?.innerText || prodP?.textContent || imgEl?.getAttribute('alt') || '') || 'Producto Cashea';
    const sku = clean(skuP?.innerText || skuP?.textContent || '');

    const pregP = tds[1].querySelector('p.luz-text-body-sb') || tds[1].querySelector('p');
    const pregunta = clean(pregP?.innerText || pregP?.textContent || '');
    const respP = replyBlock.querySelector('p.luz-text-caption[data-color="secondary"]') || replyBlock.querySelector('p');
    const respFechaEl = replyBlock.querySelector('span.luz-text-caption[data-color="disabled"]') || replyBlock.querySelector('span');
    const respuesta_manual = clean(respP?.innerText || respP?.textContent || '');
    const respuesta_fecha = clean(respFechaEl?.innerText || respFechaEl?.textContent || '');
    const fecha = clean(tds[2].innerText || tds[2].textContent || '');

    if (pregunta && respuesta_manual) {
      out.push({ question_id: qid, producto, sku, imagen_url, pregunta, respuesta_manual, respuesta_fecha, fecha });
    }
  }
  return out;
})()
"""


def build_js_open_menu_and_click(question_id: str, pregunta: str, producto: str, menu_prefix: str, fallback_text: str) -> str:
    payload = json.dumps(
        {
            "qid": question_id,
            "pregunta": pregunta,
            "producto": producto,
            "prefix": menu_prefix,
            "fallback": fallback_text,
        },
        ensure_ascii=False,
    )
    return f"""
(() => {{
  const cfg = {payload};
  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const isVis = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }};
  let btn = cfg.qid ? document.querySelector(`button[data-testid="question-actions-${{CSS.escape(cfg.qid)}}"]`) : null;
  let uuid = cfg.qid || '';
  if (!btn || !isVis(btn)) {{
    const targetQ = norm(cfg.pregunta);
    const targetP = norm(cfg.producto);
    let bestScore = -1;
    for (const row of document.querySelectorAll('table tbody tr')) {{
      const b = row.querySelector('button[aria-label="Acciones de la pregunta"]');
      const tds = row.querySelectorAll('td');
      if (!b || tds.length < 2) continue;
      const pTxt = norm(tds[0].innerText);
      const qTxt = norm(tds[1].innerText);
      if (qTxt.includes(targetQ)) {{
        const sc = 1 + (targetP && pTxt.includes(targetP) ? 2 : 0);
        if (sc > bestScore) {{
          bestScore = sc;
          btn = b;
          const tid = b.getAttribute('data-testid') || '';
          uuid = tid.startsWith('question-actions-') ? tid.slice('question-actions-'.length) : '';
        }}
      }}
    }}
  }}
  if (!btn) return {{ ok: false, reason: 'row_not_found' }};
  btn.scrollIntoView({{ behavior: 'instant', block: 'center' }});
  const opts = {{ bubbles: true, cancelable: true, view: window, button: 0, buttons: 1 }};
  btn.dispatchEvent(new PointerEvent('pointerdown', {{ ...opts, pointerId: 1, pointerType: 'mouse', isPrimary: true }}));
  btn.dispatchEvent(new MouseEvent('mousedown', opts));
  btn.dispatchEvent(new PointerEvent('pointerup', {{ ...opts, pointerId: 1, pointerType: 'mouse', isPrimary: true }}));
  btn.dispatchEvent(new MouseEvent('mouseup', opts));
  btn.click();
  return {{ ok: true, uuid }};
}})()
"""


def build_js_click_menuitem(uuid: str, prefix: str, fallback_text: str) -> str:
    payload = json.dumps({"uuid": uuid, "prefix": prefix, "fallback": fallback_text}, ensure_ascii=False)
    return f"""
(() => {{
  const cfg = {payload};
  const clean = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  let el = cfg.uuid ? document.querySelector(`[data-testid="${{cfg.prefix}}${{CSS.escape(cfg.uuid)}}"]`) : null;
  if (!el) {{
    el = Array.from(document.querySelectorAll('[role="menu"] [role="menuitem"], [role="menuitem"]'))
      .find(x => clean(x.innerText) === clean(cfg.fallback));
  }}
  if (!el) return false;
  el.click();
  return true;
}})()
"""


def build_js_fill_and_submit_answer(respuesta: str) -> str:
    payload = json.dumps({"respuesta": respuesta[:500]}, ensure_ascii=False)
    return f"""
(() => {{
  const cfg = {payload};
  const ta = document.querySelector('textarea[data-testid="answer-question-textarea"], #answer-question-textarea');
  if (!ta) return {{ ok: false, reason: 'no_textarea' }};
  ta.focus();
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
  if (setter) setter.call(ta, cfg.respuesta);
  else ta.value = cfg.respuesta;
  ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
  ta.dispatchEvent(new Event('change', {{ bubbles: true }}));
  return {{ ok: true }};
}})()
"""


JS_CLICK_SUBMIT_ANSWER = r"""
(() => {
  const btn = document.querySelector('button[data-testid="answer-question-submit"]');
  if (!btn || btn.disabled) return false;
  btn.click();
  return true;
})()
"""

JS_IS_ANSWER_MODAL_CLOSED = r"""
(() => {
  const ta = document.querySelector('textarea[data-testid="answer-question-textarea"], #answer-question-textarea');
  if (!ta) return true;
  const r = ta.getBoundingClientRect();
  return r.width === 0 && r.height === 0;
})()
"""


def build_js_select_report_and_submit(motivo: str, detalle: str) -> str:
    payload = json.dumps({"motivo": motivo, "detalle": detalle[:500]}, ensure_ascii=False)
    return f"""
(() => {{
  const cfg = {payload};
  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const isVis = (el) => {{
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }};
  const combo = document.querySelector('button[role="combobox"]');
  if (combo && isVis(combo)) {{
    const opts = {{ bubbles: true, cancelable: true, view: window, button: 0, buttons: 1 }};
    combo.dispatchEvent(new PointerEvent('pointerdown', {{ ...opts, pointerId: 1, pointerType: 'mouse', isPrimary: true }}));
    combo.click();
  }}
  if (cfg.detalle) {{
    const ta = Array.from(document.querySelectorAll('textarea')).find(t => isVis(t) && t.id !== 'intercom-composer');
    if (ta) {{
      ta.focus();
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
      if (setter) setter.call(ta, cfg.detalle);
      else ta.value = cfg.detalle;
      ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
    }}
  }}
  return true;
}})()
"""


def build_js_choose_report_option_and_send(motivo: str) -> str:
    payload = json.dumps({"motivo": motivo}, ensure_ascii=False)
    return f"""
(() => {{
  const cfg = {payload};
  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const opts = Array.from(document.querySelectorAll('[role="option"]'));
  const chosen = opts.find(o => norm(o.innerText).includes(norm(cfg.motivo))) || opts[0];
  if (chosen) chosen.click();
  return Boolean(chosen);
}})()
"""


JS_CLICK_SUBMIT_REPORT = r"""
(() => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const btn = Array.from(document.querySelectorAll('button')).find(b => norm(b.innerText).includes('reportar y eliminar'));
  if (!btn || btn.disabled) return false;
  btn.click();
  return true;
})()
"""


# ---------------------------------------------------------------------------
# Coordinador del ciclo de vida: Mini ventana Login -> Interfaz Bot
# ---------------------------------------------------------------------------


class CasheaDesktopController:
    def __init__(self, login_win: webview.Window, bot_win: webview.Window, forzar_login_inicial: bool = False) -> None:
        self.login_win = login_win
        self.bot_win = bot_win
        self.forzar_login_inicial = forzar_login_inicial
        self.stop_event = threading.Event()
        self.bot_visible = False
        self.last_cycle_ts = 0.0
        self.comercio_actual = ""

    def _eval(self, js: str) -> Any:
        try:
            return self.login_win.evaluate_js(js)
        except Exception as exc:
            logger.debug("evaluate_js error: %s", exc)
            return None

    def _esperar_tabla_lista(self, max_seg: int = 12) -> None:
        fin = time.monotonic() + max_seg
        while time.monotonic() < fin and not self.stop_event.is_set():
            st = self._eval(JS_TABLE_READY)
            if isinstance(st, dict) and st.get("ready"):
                return
            time.sleep(0.45)

    def _publicar_respuesta(self, item: dict[str, Any]) -> bool:
        self._eval(JS_SELECT_TAB_PENDING)
        time.sleep(0.5)
        self._esperar_tabla_lista(8)

        opened = self._eval(
            build_js_open_menu_and_click(
                item.get("question_id", ""),
                item.get("pregunta", ""),
                item.get("producto", ""),
                "question-answer-",
                "Responder",
            )
        )
        if not isinstance(opened, dict) or not opened.get("ok"):
            return False

        time.sleep(0.4)
        clicked = self._eval(build_js_click_menuitem(opened.get("uuid", ""), "question-answer-", "Responder"))
        if not clicked:
            return False

        time.sleep(0.7)
        filled = self._eval(build_js_fill_and_submit_answer(item.get("respuesta_manual", "")))
        if not isinstance(filled, dict) or not filled.get("ok"):
            return False

        time.sleep(0.4)
        submitted = False
        for _ in range(10):
            if self._eval(JS_CLICK_SUBMIT_ANSWER):
                submitted = True
                break
            time.sleep(0.25)

        if not submitted:
            return False

        for _ in range(25):
            if self._eval(JS_IS_ANSWER_MODAL_CLOSED):
                return True
            time.sleep(0.35)
        return False

    def _reportar_pregunta(self, item: dict[str, Any]) -> bool:
        self._eval(JS_SELECT_TAB_PENDING)
        time.sleep(0.5)
        self._esperar_tabla_lista(8)

        opened = self._eval(
            build_js_open_menu_and_click(
                item.get("question_id", ""),
                item.get("pregunta", ""),
                item.get("producto", ""),
                "question-report-",
                "Reportar",
            )
        )
        if not isinstance(opened, dict) or not opened.get("ok"):
            return False

        time.sleep(0.4)
        if not self._eval(build_js_click_menuitem(opened.get("uuid", ""), "question-report-", "Reportar")):
            return False

        time.sleep(0.6)
        self._eval(build_js_select_report_and_submit(item.get("reporte_motivo", "Otro"), item.get("reporte_detalle", "")))
        time.sleep(0.4)
        self._eval(build_js_choose_report_option_and_send(item.get("reporte_motivo", "Otro")))
        time.sleep(0.4)

        for _ in range(10):
            if self._eval(JS_CLICK_SUBMIT_REPORT):
                time.sleep(1.5)
                return True
            time.sleep(0.25)
        return False

    def _mostrar_interfaz_bot(self) -> None:
        if self.bot_visible:
            return
        logger.info("Sesión activa detectada. Cambiando a la interfaz del Bot en la misma ventana...")
        try:
            # Igualar posición y tamaño exactos para transición continua en una sola ventana
            x, y = getattr(self.login_win, "x", None), getattr(self.login_win, "y", None)
            w, h = getattr(self.login_win, "width", 1180), getattr(self.login_win, "height", 800)
            if isinstance(w, int) and isinstance(h, int) and w >= 400 and h >= 400:
                self.bot_win.resize(w, h)
            if isinstance(x, int) and isinstance(y, int):
                self.bot_win.move(x, y)
        except Exception:
            pass
        try:
            self.bot_win.load_url(f"{API_BASE_URL}/?native=1")
            self.bot_win.show()
        except Exception:
            pass
        try:
            self.login_win.hide()
        except Exception:
            pass
        self.bot_visible = True

    def _mostrar_ventana_login(self) -> None:
        if not self.bot_visible:
            return
        logger.info("La sesión expiró; mostrando pantalla de login de Cashea en la misma ventana...")
        self.bot_visible = False
        try:
            x, y = getattr(self.bot_win, "x", None), getattr(self.bot_win, "y", None)
            w, h = getattr(self.bot_win, "width", 1180), getattr(self.bot_win, "height", 800)
            if isinstance(w, int) and isinstance(h, int) and w >= 400 and h >= 400:
                self.login_win.resize(w, h)
            if isinstance(x, int) and isinstance(y, int):
                self.login_win.move(x, y)
        except Exception:
            pass
        try:
            self.login_win.show()
            self.bot_win.hide()
        except Exception:
            pass

    def _cerrar_sesion_y_pedir_login(self) -> None:
        logger.info("Limpiando sesión actual para ingresar con otra cuenta de Cashea...")
        self.comercio_actual = ""
        self._mostrar_ventana_login()
        try:
            self._eval(JS_CLEAR_BROWSER_STORAGE)
        except Exception:
            pass
        try:
            self.login_win.clear_cookies()
        except Exception as exc:
            logger.warning("clear_cookies devolvió aviso: %s", exc)
        try:
            self.login_win.load_url(CASHEA_LOGIN_URL)
        except Exception:
            pass
        reportar_estado(
            "requiere_login",
            "Ingresa tu usuario y contraseña de Cashea en la ventana principal.",
            forzar_revision=False,
            cambiar_cuenta_pendiente=False,
            comercio_actual="",
        )
        time.sleep(2.0)

    def _ejecutar_ciclo_sync(self, refrescar_suave: bool = True) -> None:
        # Asegurar que el WebView oculto esté en /preguntas
        st_page = self._eval(JS_CHECK_LOGIN_STATE)
        if not isinstance(st_page, dict) or not st_page.get("onCashea"):
            return
        if st_page.get("onLogin"):
            reportar_estado("requiere_login", "Inicia sesión en la mini ventana de Cashea.")
            self._mostrar_ventana_login()
            return

        if "/preguntas" not in (st_page.get("url") or "").lower():
            self.login_win.load_url(CASHEA_PREGUNTAS_URL)
            time.sleep(3.0)

        # Refresco suave (Respondidas -> Pendientes) para pedir datos frescos y capturar historial respondido
        answered_rows: list[dict[str, Any]] = []
        if refrescar_suave:
            self._eval(JS_SELECT_TAB_ANSWERED)
            time.sleep(1.6)
            res_ans = self._eval(JS_EXTRACT_ANSWERED)
            if isinstance(res_ans, list):
                answered_rows = res_ans
            self._eval(JS_SELECT_TAB_PENDING)
            time.sleep(1.0)

        self._esperar_tabla_lista(10)

        # 1. Publicar respuestas y reportes en cola desde el dashboard/móvil
        try:
            existentes = api_get("/api/preguntas") or []
        except Exception as exc:
            logger.error("Error leyendo /api/preguntas: %s", exc)
            return

        publicadas = 0
        for item in existentes:
            if not isinstance(item, dict):
                continue
            if item.get("estado") == "lista_para_enviar" and (item.get("respuesta_manual") or "").strip():
                if self._publicar_respuesta(item):
                    api_post("/api/marcar_publicada", {"hash": item["hash"]})
                    publicadas += 1
                    time.sleep(1.2)
            elif item.get("estado") == "lista_para_reportar":
                if self._reportar_pregunta(item):
                    api_post("/api/marcar_reportada", {"hash": item["hash"]})
                    publicadas += 1
                    time.sleep(1.2)

        if publicadas > 0:
            try:
                existentes = api_get("/api/preguntas") or existentes
            except Exception:
                pass

        # 2. Extraer preguntas pendientes visibles
        pendientes_dom = self._eval(JS_EXTRACT_PENDING)
        pendientes_dom = pendientes_dom if isinstance(pendientes_dom, list) else []

        lote_pendientes: list[dict[str, Any]] = []
        for raw in pendientes_dom:
            h = generar_hash(raw.get("producto", ""), raw.get("pregunta", ""))
            lote_pendientes.append(
                {
                    "hash": h,
                    "question_id": raw.get("question_id", ""),
                    "producto": raw.get("producto", "Producto Cashea"),
                    "sku": raw.get("sku", ""),
                    "cliente": raw.get("cliente", ""),
                    "imagen_url": raw.get("imagen_url", ""),
                    "pregunta": raw.get("pregunta", ""),
                    "fecha": raw.get("fecha", "Reciente"),
                    "categoria": "otro",
                    "borrador_ia": "",
                    "estado": "pendiente",
                    "respuesta_manual": "",
                }
            )

        insertadas = 0
        if lote_pendientes:
            try:
                res = api_post("/api/nuevas", lote_pendientes)
                insertadas = int(res.get("insertadas") or 0)
            except Exception as exc:
                logger.error("Error sincronizando pendientes: %s", exc)

        # 3. Sincronizar Respondidas silenciosamente (sin alertas)
        if answered_rows:
            lote_resp: list[dict[str, Any]] = []
            for raw in answered_rows:
                h = generar_hash(raw.get("producto", ""), raw.get("pregunta", ""))
                lote_resp.append(
                    {
                        "hash": h,
                        "question_id": raw.get("question_id", ""),
                        "producto": raw.get("producto", "Producto Cashea"),
                        "sku": raw.get("sku", ""),
                        "cliente": "",
                        "imagen_url": raw.get("imagen_url", ""),
                        "pregunta": raw.get("pregunta", ""),
                        "fecha": raw.get("fecha", ""),
                        "categoria": "otro",
                        "borrador_ia": "",
                        "respuesta_manual": raw.get("respuesta_manual", ""),
                        "respuesta_fecha": raw.get("respuesta_fecha", ""),
                        "estado": "publicada",
                    }
                )
            try:
                api_post("/api/nuevas", lote_resp)
            except Exception:
                pass

        nombre_comercio = self._eval(JS_EXTRACT_MERCHANT_NAME)
        if isinstance(nombre_comercio, str) and nombre_comercio.strip():
            self.comercio_actual = nombre_comercio.strip()

        resumen = (
            f"Conectado ({self.comercio_actual or 'Cashea'}) · {insertadas} nueva(s) pregunta(s)."
            if insertadas > 0
            else f"Conectado ({self.comercio_actual or 'Cashea'}) · {len(pendientes_dom)} pendiente(s)."
        )
        reportar_estado("activo", resumen, forzar_revision=False, comercio_actual=self.comercio_actual)
        logger.info(resumen)

    def run_loop(self) -> None:
        # Pequeña espera inicial para que cargue WebView2
        time.sleep(2.5)
        if self.forzar_login_inicial:
            self._cerrar_sesion_y_pedir_login()
        else:
            reportar_estado("requiere_login", "Inicia sesión en la ventana de Cashea para abrir el Bot.")

        while not self.stop_event.is_set():
            try:
                # Revisar si el usuario pulsó 'Cambiar cuenta' desde PC o móvil
                try:
                    bot_st_pre = api_get("/api/estado_bot", timeout=3)
                    if isinstance(bot_st_pre, dict) and bot_st_pre.get("cambiar_cuenta_pendiente"):
                        self._cerrar_sesion_y_pedir_login()
                        continue
                except Exception:
                    pass

                st = self._eval(JS_CHECK_LOGIN_STATE)
                if not isinstance(st, dict) or not st.get("onCashea"):
                    time.sleep(1.0)
                    continue

                if st.get("onLogin"):
                    if self.bot_visible:
                        self._mostrar_ventana_login()
                    time.sleep(1.0)
                    continue

                # Sesión iniciada: confirmar 1.5s después para evitar redirección SPA inicial
                if not self.bot_visible:
                    time.sleep(1.5)
                    st2 = self._eval(JS_CHECK_LOGIN_STATE)
                    if isinstance(st2, dict) and st2.get("onLogin"):
                        continue
                    self._mostrar_interfaz_bot()
                    # Primera sincronización inmediata al entrar
                    self._ejecutar_ciclo_sync(refrescar_suave=True)
                    self.last_cycle_ts = time.monotonic()
                    continue

                # Leer intervalo configurado (por defecto 600s = 10 min), horario activo (08:00-00:00) y forzar_revision
                intervalo = 600
                horario_inicio = "08:00"
                horario_fin = "00:00"
                forzado = False
                try:
                    cfg = api_get("/api/config", timeout=4)
                    if isinstance(cfg, dict):
                        if cfg.get("intervalo_segundos"):
                            intervalo = max(15, int(cfg["intervalo_segundos"]))
                        horario_inicio = str(cfg.get("horario_inicio") or "08:00")
                        horario_fin = str(cfg.get("horario_fin") or "00:00")
                    bot_st = api_get("/api/estado_bot", timeout=4)
                    forzado = isinstance(bot_st, dict) and bool(bot_st.get("forzar_revision"))
                except Exception:
                    pass

                en_horario = esta_en_horario_activo(horario_inicio, horario_fin)
                if forzado or (en_horario and (time.monotonic() - self.last_cycle_ts >= intervalo)):
                    self._ejecutar_ciclo_sync(refrescar_suave=True)
                    self.last_cycle_ts = time.monotonic()
                elif not en_horario:
                    if time.monotonic() - self.last_cycle_ts >= 60:
                        reportar_estado(
                            "en_pausa_horario",
                            f"En pausa fuera de horario (refresco cada {round(intervalo/60)} min activo de {horario_inicio} a {horario_fin}).",
                            forzar_revision=False,
                            comercio_actual=self.comercio_actual,
                        )
                        self.last_cycle_ts = time.monotonic()
            except Exception as exc:
                logger.error("Error en bucle nativo: %s", exc)
            time.sleep(3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Cashea Merchant Web · Bot con WebView2 nativo.")
    parser.add_argument(
        "--login",
        action="store_true",
        help="Cierra cualquier sesión previa y abre directamente la pantalla de usuario y contraseña de Cashea.",
    )
    args = parser.parse_args()

    WEBVIEW_STORAGE.mkdir(parents=True, exist_ok=True)
    asegurar_servidor_local()

    url_inicial = CASHEA_LOGIN_URL if args.login else CASHEA_PREGUNTAS_URL

    # 1. Ventana principal inicial en Cashea (sin ventana emergente aparte; se oculta al loguear)
    login_win = webview.create_window(
        "Cashea Merchant Web · Bot",
        url_inicial,
        width=1180,
        height=800,
        resizable=True,
    )

    # 2. Interfaz del Bot que reemplaza exactamente la misma posición y tamaño tras iniciar sesión
    bot_win = webview.create_window(
        "Cashea Merchant Web · Bot",
        f"{API_BASE_URL}/?native=1",
        width=1180,
        height=800,
        resizable=True,
        hidden=True,
    )

    controller = CasheaDesktopController(login_win, bot_win, forzar_login_inicial=args.login)

    def on_bot_closed() -> None:
        controller.stop_event.set()
        try:
            login_win.destroy()
        except Exception:
            pass

    def on_login_closed() -> None:
        if not controller.bot_visible:
            controller.stop_event.set()
            try:
                bot_win.destroy()
            except Exception:
                pass

    bot_win.events.closed += on_bot_closed
    login_win.events.closed += on_login_closed

    webview.start(
        controller.run_loop,
        gui="edgechromium",
        private_mode=False,
        storage_path=str(WEBVIEW_STORAGE),
    )


if __name__ == "__main__":
    main()
