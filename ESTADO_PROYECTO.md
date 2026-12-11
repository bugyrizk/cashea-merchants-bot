# Estado y Punto de Control del Proyecto — Cashea Merchants Bot

**Carpeta local:** `C:\Users\Usuario\.gemini\antigravity\scratch\cashea-merchants-bot`  
**Repositorio GitHub (privado):** https://github.com/bugyrizk/cashea-merchants-bot  
**Última actualización:** 11/12/2026

---

## 1. Todo lo que ya está funcionando y guardado localmente

- **Entorno virtual `.venv`** (Python 3.14.3) listo con `fastapi`, `uvicorn`, `playwright`, `google-genai`, `python-dotenv` y `pywebview` (Edge WebView2).
- **App nativa de una sola ventana (`app_cashea.py` + `Abrir_Cashea_Bot.bat` + `Cambiar_Cuenta_Cashea.bat`):**
  - Abre el login real de Cashea en **Microsoft Edge WebView2** nativo (sin bloqueo anti-bot de Playwright).
  - Al iniciar sesión, cambia en la misma ventana a la interfaz del Bot manteniendo la sesión viva en `sesion_webview2/`.
  - Soporte **multi-cuenta** (`🔄 Cambiar cuenta` / `POST /api/cambiar_cuenta` / `Cambiar_Cuenta_Cashea.bat`) que limpia cookies y almacenamiento y muestra el nombre del comercio activo en la barra lateral.
- **Backend FastAPI (`servidor.py`, puerto `8000`):**
  - Endpoints: `GET /` (con `Cache-Control: no-store`), `GET /manifest.webmanifest`, `GET /api/imagen_proxy` (caché local en `cache_imagenes/`), `GET /api/preguntas`, `POST /api/nuevas` (alertas **solo** para preguntas nuevas, nunca para pendientes anteriores ni respondidas), `POST /api/responder`, `POST /api/marcar_publicada`, `POST /api/reportar`, `POST /api/marcar_reportada`, `GET/POST /api/respuestas_rapidas`, `GET/POST /api/config`, `GET/POST /api/estado_bot`, `POST /api/revisar_ahora`, `POST /api/cambiar_cuenta`, `POST /api/iniciar_bot_login`, `POST /api/notificaciones/probar`.
  - Notificaciones push móviles integradas para **ntfy.sh** y **Telegram**.
- **Interfaz visual Cashea Merchant Web (`dashboard_movil.html`):**
  - Copia visual y funcional de Cashea Merchants (barra lateral con todas las secciones y enlaces reales: *Órdenes*, *Cierre de caja*, *Movimientos*, *Beneficios del Club*, *Reportes*, *Tienda online → Inventario / Entregas / Preguntas*, *Ayuda*, *Mi Negocio*, *Tu cuenta*).
  - **Preguntas:** fotos reales cacheadas localmente (`82×82`), ficha de producto ampliable, menú `⋮` (*Responder*, *Reportar* con modal oficial, *Ver producto*), botón principal **`Responder`**, campo de respuesta en blanco (`0/500`), botón **`⚡ Rápidas ▾`** con editor persistente de respuestas rápidas, y pestaña **`Respondidas`** cargada con el historial real.
  - **Horario automático:** refresco cada **10 minutos (`600` s)** activo de **`08:00` a `00:00`** (8 am – 12 am), editable en **`⚙` Bot y Alertas**; acciones manuales disponibles a cualquier hora.

---

## 2. Cómo reanudar mañana en 1 clic

- **Modo recomendado (todo en uno — abre servidor + login/sesión Edge WebView2 + interfaz del Bot):**
  - Doble clic en `Abrir_Cashea_Bot.bat` (o `Cambiar_Cuenta_Cashea.bat` para entrar con otra cuenta).
- **Acceso desde el móvil (misma red Wi-Fi):**
  - `http://192.168.0.105:8000` (o la IPv4 local que muestre `ipconfig`).

---

## 3. Pendiente para continuar mañana (cuando decidas)

- Pulir cualquier detalle adicional de la interfaz o sincronización de otras secciones (ej. *Entregas* u *Órdenes*).
- Empaquetado final en **app de escritorio Windows** y **app móvil Android / iOS (Capacitor con WebView nativo)**.
