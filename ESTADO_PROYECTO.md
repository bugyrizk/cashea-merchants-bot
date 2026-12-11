# Estado y Punto de Control del Proyecto — Cashea Merchants Bot

**Carpeta del proyecto:** `C:\Users\Usuario\.gemini\antigravity\scratch\cashea-merchants-bot`  
**Última actualización:** 10/12/2026

---

## 1. Lo que ya está construido y probado

- **Entorno virtual `.venv`** (Python 3.14.3) con todas las dependencias instaladas (`fastapi`, `uvicorn`, `playwright`, `google-genai`, `python-dotenv`) + navegador **Chromium** de Playwright.
- **`servidor.py`** (FastAPI en `0.0.0.0:8000`):
  - Persistencia atómica en `preguntas_cashea.json`, configuración local en `config_cashea.json` y estado del bot en `estado_bot.json`.
  - Endpoints: `GET /`, `GET /api/preguntas`, `POST /api/nuevas` (deduplicación por `hash` + notificación push automática), `POST /api/responder`, `POST /api/marcar_publicada`, `GET/POST /api/config`, `GET /api/config/worker`, `GET/POST /api/estado_bot`, `POST /api/revisar_ahora`, `POST /api/notificaciones/probar`.
  - Notificaciones push móviles integradas para **ntfy.sh** y **Telegram**.
- **`dashboard_movil.html`** (Mobile-first en un solo archivo):
  - Auto-refresco cada 15 s preservando lo que escribes en el textarea activo.
  - Pestañas **Pendientes** e **Historial**, buscador, filtros por categoría, SKU, nombre del cliente, límite `0/500`, botones **Enviar a Cashea** y **Solo Copiar**.
  - Panel móvil **⚙️ Cuenta y Notificaciones** + alertas y sonido en navegador + botón **Probar notificación**.
- **`bot_cashea.py`**:
  - Actualizado con los **selectores DOM reales verificados** en `https://merchants.cashea.app/preguntas`.

---

## 2. Selectores reales verificados de Cashea Merchants (`/preguntas`)

- **URL de preguntas:** `https://merchants.cashea.app/preguntas`
- **Pestaña Pendientes:** `#questions-tab-pending` (badge: `[data-testid="questions-pending-badge"]`)
- **Tabla de preguntas:** `table tbody tr` (esperar a que desaparezcan las 10 filas *skeleton* iniciales y aparezca `button[aria-label="Acciones de la pregunta"]`).
- **Columnas por fila (`td`):**
  1. **Producto (`td:nth-child(1)`):** título en `p.luz-text-body-sb`, SKU en `p.luz-text-caption[data-color="secondary"]`.
  2. **Pregunta (`td:nth-child(2)`):** pregunta en `p.luz-text-body-sb`, cliente en `p.luz-text-caption`.
  3. **Fecha (`td:nth-child(3)`):** texto relativo (ej. `Nueva · hace alrededor de 1 hora`).
  4. **Acciones (`td:nth-child(4)`):** botón de tres puntos `button[aria-label="Acciones de la pregunta"][data-testid="question-actions-<uuid>"]`.
- **Flujo de respuesta:**
  1. Clic en `button[data-testid="question-actions-<uuid>"]` → abre menú Radix `[role="menu"]`.
  2. Clic en `[data-testid="question-answer-<uuid>"]` (**Responder**).
  3. Modal sin `role="dialog"`: textarea exacto `[data-testid="answer-question-textarea"]` (`#answer-question-textarea`, `maxlength="500"`, evita el `<textarea>` oculto de Intercom).
  4. Botón enviar: `button[data-testid="answer-question-submit"]` (**Responder**, habilitado al escribir texto) y cancelar: `button[data-testid="answer-question-cancel"]`.

---

## 3. Extensión de Chrome lista (solución sin reCAPTCHA)

- **Hallazgo en `/login`:** `https://merchants.cashea.app/login` usa **Google reCAPTCHA Enterprise invisible**, que rechaza inicios de sesión dentro del navegador automatizado de Playwright (`Chrome for Testing`).
- **Solución implementada en `extension_chrome/` (Manifest V3):**
  - `manifest.json`, `background.js`, `content.js`, `popup.html`, `popup.js`.
  - Corre directamente en tu **Google Chrome normal** sobre tu pestaña autenticada de `https://merchants.cashea.app/preguntas`.
  - `servidor.py` ahora genera automáticamente la clasificación y borrador con **Gemini (`gemini-2.5-flash`)** al recibir preguntas nuevas desde la extensión y dispara notificaciones push (`ntfy.sh` / Telegram).
  - Para instalarla en Chrome:
    1. Abre `chrome://extensions`
    2. Activa **Modo de desarrollador** (esquina superior derecha)
    3. Haz clic en **Cargar descomprimida** y selecciona `C:\Users\Usuario\.gemini\antigravity\scratch\cashea-merchants-bot\extension_chrome`
    4. Abre (o recarga) `https://merchants.cashea.app/preguntas` en Chrome: verás la pastilla verde **Cashea Bot · Activo** abajo a la derecha.

---

## 4. Comandos rápidos para retomar

```powershell
cd C:\Users\Usuario\.gemini\antigravity\scratch\cashea-merchants-bot
.\.venv\Scripts\python.exe servidor.py
```
Dashboard en PC: `http://127.0.0.1:8000`  
Dashboard en móvil (misma red local): `http://192.168.0.105:8000`
