# Automatización de Preguntas — Cashea Merchants

Proyecto completo para monitorear, clasificar, redactar borradores con **Google Gemini (`gemini-2.5-flash`)**, recibir **notificaciones push en cualquier móvil** y responder preguntas de clientes en [Cashea Merchants](https://merchants.cashea.app/preguntas) desde un **Dashboard web móvil** servido por **FastAPI**, con publicación automática vía **Playwright**.

---

## Estructura del proyecto

- `servidor.py`: Backend FastAPI (puerto `8000`), persistencia en `preguntas_cashea.json`, configuración remota (`config_cashea.json`), borradores automáticos con **Gemini (`gemini-2.5-flash`)**, estado en vivo y notificaciones push (`ntfy.sh` y Telegram).
- `extension_chrome/`: **Extensión local de Google Chrome (Manifest V3)** recomendada para sincronizar y publicar directo desde tu Chrome normal (evita el bloqueo de reCAPTCHA Enterprise en `/login`).
- `bot_cashea.py`: Worker Playwright alternativo con sesión persistente (`./sesion_cashea`).
- `dashboard_movil.html`: Interfaz web mobile-first con panel **⚙️ Cuenta y Notificaciones**, auto-refresco cada 15 s (sin perder lo que escribes), alertas del navegador + sonido, y botones táctiles **Enviar a Cashea** y **Solo Copiar**.
- `requirements.txt`: Dependencias Python del proyecto.
- `.env.example`: Plantilla de variables de entorno.

---

## Instalación

1. **Crear y activar el entorno virtual** (PowerShell):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Instalar dependencias y Chromium**:
   ```powershell
   pip install -r requirements.txt
   python -m playwright install chromium
   ```

3. **Configurar `.env` (opcional, también puedes hacerlo desde el móvil)**:
   ```powershell
   Copy-Item .env.example .env
   ```

---

## Uso paso a paso (recomendado: Extensión en tu Google Chrome normal)

### 1. Inicia el servidor FastAPI
```powershell
python servidor.py
```

### 2. Carga la extensión en tu Google Chrome normal (1 sola vez)
1. Abre `chrome://extensions` en Google Chrome.
2. Activa **Modo de desarrollador** (arriba a la derecha).
3. Haz clic en **Cargar descomprimida** y elige la carpeta `extension_chrome`.
4. Abre (o recarga) `https://merchants.cashea.app/preguntas` en Chrome con tu sesión normal: verás el indicador verde **Cashea Bot · Activo** abajo a la derecha.

*(Opcional: también existe el worker standalone `python bot_cashea.py`, aunque Cashea usa reCAPTCHA Enterprise en `/login` para navegadores automatizados).*

### 2. Abre el dashboard desde tu móvil
- En tu PC: `http://127.0.0.1:8000`
- En cualquier móvil conectado a tu red Wi-Fi: `http://<TU_IP_LOCAL>:8000` (usa `ipconfig` para ver tu IPv4).

### 3. Configura cuenta y notificaciones en 1 minuto (toca `⚙` arriba a la derecha)
1. **Cuenta de Cashea Merchants**: ingresa tu correo y contraseña y toca **Guardar y conectar**. El bot leerá los datos automáticamente en menos de 3 segundos.
2. **Notificaciones push al móvil (opción más fácil: `ntfy.sh`)**:
   - Instala la app gratuita **ntfy** en Android o iPhone.
   - En el dashboard, toca **Generar** junto a *ntfy.sh* (creará un tema privado, ej. `cashea-preguntas-x9k2a1`).
   - En la app **ntfy** de tu móvil, toca `+` y suscríbete a ese mismo nombre de tema.
   - Toca **Probar notificación** en el dashboard para comprobar que llega al instante a tu celular.
   - *(Opcional)* También puedes activar **Alertas y sonido en el navegador** o configurar un **Bot de Telegram** (`Token` + `Chat ID`).
3. **Gemini IA**: pega tu `GEMINI_API_KEY` para activar la clasificación y los borradores automáticos con `gemini-2.5-flash`.

---

## Endpoints FastAPI

| Método | Ruta | Descripción |
| --- | --- | --- |
| `GET` | `/` | Sirve `dashboard_movil.html` |
| `GET` | `/api/preguntas` | Devuelve todas las preguntas almacenadas en `preguntas_cashea.json` |
| `POST` | `/api/nuevas` | Inserta preguntas nuevas al inicio evitando duplicados y dispara notificaciones push |
| `POST` | `/api/responder` | Guarda `respuesta_manual`, actualiza estado y solicita revisión inmediata del bot |
| `POST` | `/api/marcar_publicada` | Marca una pregunta como `publicada` |
| `GET` / `POST` | `/api/config` | Consulta (sin secretos) o actualiza cuenta Cashea, Gemini y notificaciones |
| `GET` / `POST` | `/api/estado_bot` | Consulta o actualiza el estado en vivo del bot |
| `POST` | `/api/revisar_ahora` | Solicita al bot una revisión inmediata sin esperar el intervalo |
| `POST` | `/api/notificaciones/probar` | Envía una notificación de prueba a `ntfy.sh` / Telegram |

---

## Notas importantes

- **Seguridad**: Nunca compartas ni subas `.env`, `config_cashea.json`, `sesion_cashea/` ni `preguntas_cashea.json`.
- **Verificación humana (CAPTCHA / 2FA)**: El bot nunca intenta evadir CAPTCHAs; si Cashea muestra una verificación humana, el bot te avisará en el dashboard y por notificación para que ejecutes `python bot_cashea.py --login` y la completes manualmente una sola vez.
- **Acceso fuera de tu Wi-Fi**: Para abrir el dashboard desde datos móviles fuera de casa, puedes exponer el puerto `8000` con Tailscale (recomendado por privacidad) o Cloudflare Tunnel.
