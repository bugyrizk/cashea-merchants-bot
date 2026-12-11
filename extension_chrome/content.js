(() => {
  if (window.__CASHEA_EXT_LOADED__) return;
  window.__CASHEA_EXT_LOADED__ = true;

  const CHECK_FORCE_MS = 5000;
  const FULL_CYCLE_MS = 600000;
  const SPA_REFRESH_MS = 600000;

  let isRunningCycle = false;
  let lastFullCycleAt = 0;
  let lastSpaRefreshAt = Date.now();
  let lastReportedPath = "";
  let pillEl = null;
  let pillDotEl = null;
  let pillTextEl = null;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function normText(s) {
    return String(s || "").replace(/\s+/g, " ").trim().toLowerCase();
  }

  function cleanText(s) {
    return String(s || "").replace(/\s+/g, " ").trim();
  }

  async function sha256Short(producto, pregunta) {
    const key = `${normText(producto)}|${normText(pregunta)}`;
    const buf = new TextEncoder().encode(key);
    const hashBuf = await crypto.subtle.digest("SHA-256", buf);
    const hex = Array.from(new Uint8Array(hashBuf))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    return hex.slice(0, 16);
  }

  function apiRequest(method, path, body) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(
          { type: "API_REQUEST", method, path, body },
          (response) => {
            if (chrome.runtime.lastError) {
              resolve({ ok: false, status: 0, error: chrome.runtime.lastError.message });
              return;
            }
            resolve(response || { ok: false, status: 0, error: "Sin respuesta del background" });
          }
        );
      } catch (err) {
        resolve({ ok: false, status: 0, error: String(err) });
      }
    });
  }

  async function getSettings() {
    try {
      return await chrome.storage.local.get({
        enabled: true,
        autoRefreshList: true,
      });
    } catch (_) {
      return { enabled: true, autoRefreshList: true };
    }
  }

  // ---------------------------------------------------------------------------
  // Indicador flotante discreto en Cashea Merchants
  // ---------------------------------------------------------------------------

  function ensurePill() {
    if (pillEl && document.body.contains(pillEl)) return;
    if (!document.body) return;

    pillEl = document.createElement("button");
    pillEl.id = "cashea-ext-pill";
    pillEl.type = "button";
    pillEl.title = "Clic para sincronizar ahora con el Dashboard móvil";
    Object.assign(pillEl.style, {
      position: "fixed",
      right: "16px",
      bottom: "74px",
      zIndex: "99999",
      display: "inline-flex",
      alignItems: "center",
      gap: "8px",
      padding: "8px 13px",
      borderRadius: "999px",
      border: "1px solid rgba(255,255,255,0.18)",
      background: "#111827",
      color: "#ffffff",
      fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
      fontSize: "12.5px",
      fontWeight: "700",
      boxShadow: "0 8px 20px rgba(0,0,0,0.22)",
      cursor: "pointer",
    });

    pillDotEl = document.createElement("span");
    Object.assign(pillDotEl.style, {
      width: "9px",
      height: "9px",
      borderRadius: "50%",
      background: "#facc15",
      flexShrink: "0",
    });

    pillTextEl = document.createElement("span");
    pillTextEl.textContent = "Cashea Bot · Iniciando";

    pillEl.appendChild(pillDotEl);
    pillEl.appendChild(pillTextEl);

    pillEl.addEventListener("click", () => {
      if (!location.pathname.toLowerCase().includes("/preguntas")) {
        const link = document.querySelector('a[href="/preguntas"]');
        if (link) {
          link.click();
        } else {
          location.href = "https://merchants.cashea.app/preguntas";
        }
        return;
      }
      runCycle(true);
    });

    document.body.appendChild(pillEl);
  }

  function updatePill(color, text) {
    ensurePill();
    if (pillDotEl) pillDotEl.style.background = color;
    if (pillTextEl) pillTextEl.textContent = text;
  }

  // ---------------------------------------------------------------------------
  // Interacción DOM segura con React & Radix UI
  // ---------------------------------------------------------------------------

  function isVisible(el) {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function clickRadixTrigger(el) {
    if (!el) return;
    el.scrollIntoView({ behavior: "instant", block: "center" });
    const opts = { bubbles: true, cancelable: true, view: window, button: 0, buttons: 1 };
    el.dispatchEvent(new PointerEvent("pointerdown", { ...opts, pointerId: 1, pointerType: "mouse", isPrimary: true }));
    el.dispatchEvent(new MouseEvent("mousedown", opts));
    el.dispatchEvent(new PointerEvent("pointerup", { ...opts, pointerId: 1, pointerType: "mouse", isPrimary: true }));
    el.dispatchEvent(new MouseEvent("mouseup", opts));
    el.click();
  }

  function setReactTextareaValue(textarea, value) {
    textarea.focus();
    const proto = window.HTMLTextAreaElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) {
      setter.call(textarea, value);
    } else {
      textarea.value = value;
    }
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    textarea.dispatchEvent(new Event("change", { bubbles: true }));
  }

  async function waitForSelector(selector, timeoutMs = 6000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      const el = document.querySelector(selector);
      if (el && isVisible(el)) return el;
      await sleep(150);
    }
    return null;
  }

  async function waitForHidden(selector, timeoutMs = 10000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      const el = document.querySelector(selector);
      if (!el || !isVisible(el)) return true;
      await sleep(200);
    }
    return false;
  }

  function isModalOrInputBusy() {
    const modalTextarea = document.querySelector('textarea[data-testid="answer-question-textarea"], #answer-question-textarea');
    if (modalTextarea && isVisible(modalTextarea)) return true;
    const active = document.activeElement;
    if (active && (active.tagName === "TEXTAREA" || active.tagName === "INPUT")) return true;
    return false;
  }

  async function ensurePendingTabLoaded() {
    const tabPending = document.querySelector("#questions-tab-pending");
    if (tabPending && isVisible(tabPending) && tabPending.getAttribute("aria-selected") !== "true") {
      tabPending.click();
      await sleep(700);
    }

    // Esperar a que desaparezcan las filas skeleton iniciales y carguen filas reales o badge=0
    for (let i = 0; i < 20; i++) {
      if (document.querySelector('table tbody tr button[aria-label="Acciones de la pregunta"]')) {
        return true;
      }
      const badge = document.querySelector('[data-testid="questions-pending-badge"]');
      if (badge && cleanText(badge.innerText) === "0") {
        return true;
      }
      const rows = Array.from(document.querySelectorAll("table tbody tr"));
      const nonEmpty = rows.filter((r) => cleanText(r.innerText).length > 0).length;
      const hasSkeleton = rows.length > 0 && nonEmpty === 0;
      if (!hasSkeleton && rows.length === 0 && i >= 4) {
        return true;
      }
      await sleep(400);
    }
    return true;
  }

  function extractAnsweredQuestionsFromDOM() {
    const rows = Array.from(document.querySelectorAll("table tbody tr"));
    const items = [];
    for (const row of rows) {
      const tds = row.querySelectorAll("td");
      if (tds.length < 3) continue;
      const replyBlock = tds[1].querySelector("div.border-l-2");
      if (!replyBlock) continue;

      const actionsBtn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
      const testId = actionsBtn ? (actionsBtn.getAttribute("data-testid") || "") : "";
      const questionId = testId.startsWith("question-actions-") ? testId.slice("question-actions-".length) : "";

      const colProd = tds[0];
      const prodP = colProd.querySelector("p.luz-text-body-sb") || colProd.querySelector("p");
      const skuP = colProd.querySelector('p.luz-text-caption[data-color="secondary"]') || colProd.querySelectorAll("p")[1];
      const imgEl = colProd.querySelector("img");
      const imagenUrl = imgEl?.getAttribute("src") || imgEl?.src || "";
      const producto = cleanText(prodP?.innerText || prodP?.textContent || imgEl?.getAttribute("alt") || "") || "Producto Cashea";
      const sku = cleanText(skuP?.innerText || skuP?.textContent || "");

      const pregP = tds[1].querySelector("p.luz-text-body-sb") || tds[1].querySelector("p");
      const pregunta = cleanText(pregP?.innerText || pregP?.textContent || "");
      const respP = replyBlock.querySelector('p.luz-text-caption[data-color="secondary"]') || replyBlock.querySelector("p");
      const respFechaEl = replyBlock.querySelector('span.luz-text-caption[data-color="disabled"]') || replyBlock.querySelector("span");
      const respuestaManual = cleanText(respP?.innerText || respP?.textContent || "");
      const respuestaFecha = cleanText(respFechaEl?.innerText || respFechaEl?.textContent || "");
      const fecha = cleanText(tds[2].innerText || tds[2].textContent || "");

      if (pregunta && respuestaManual) {
        items.push({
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
    return items;
  }

  async function refreshCasheaListSoftly() {
    if (isModalOrInputBusy()) return [];
    const tabAnswered = document.querySelector("#questions-tab-answered");
    const tabPending = document.querySelector("#questions-tab-pending");
    let answered = [];
    if (tabAnswered && tabPending && isVisible(tabAnswered) && isVisible(tabPending)) {
      tabAnswered.click();
      await sleep(1400);
      answered = extractAnsweredQuestionsFromDOM();
      tabPending.click();
      await sleep(900);
    }
    return answered;
  }

  function extractPendingQuestionsFromDOM() {
    const rows = Array.from(document.querySelectorAll("table tbody tr"));
    const items = [];

    for (const row of rows) {
      const actionsBtn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
      if (!actionsBtn) continue;

      const tds = row.querySelectorAll("td");
      if (tds.length < 3) continue;

      const testId = actionsBtn.getAttribute("data-testid") || "";
      const questionId = testId.startsWith("question-actions-")
        ? testId.slice("question-actions-".length)
        : "";

      const colProd = tds[0];
      const prodP = colProd.querySelector("p.luz-text-body-sb") || colProd.querySelector("p");
      const skuP =
        colProd.querySelector('p.luz-text-caption[data-color="secondary"]') ||
        colProd.querySelectorAll("p")[1];
      const imgEl = colProd.querySelector("img");
      const imgAlt = imgEl?.getAttribute("alt") || "";
      const imagenUrl = imgEl?.getAttribute("src") || imgEl?.src || "";
      const producto = cleanText(prodP?.innerText || prodP?.textContent || imgAlt) || "Producto Cashea";
      const sku = cleanText(skuP?.innerText || skuP?.textContent || "");

      const colPreg = tds[1];
      const pregP = colPreg.querySelector("p.luz-text-body-sb") || colPreg.querySelector("p");
      const cliP = colPreg.querySelector("p.luz-text-caption") || colPreg.querySelectorAll("p")[1];
      const pregunta = cleanText(pregP?.innerText || pregP?.textContent || "");
      const cliente = cleanText(cliP?.innerText || cliP?.textContent || "");

      const fecha = cleanText(tds[2].innerText || tds[2].textContent || "") || "Reciente";

      if (pregunta.length >= 2) {
        items.push({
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

    return items;
  }

  function findActionsButtonForItem(item) {
    if (item.question_id) {
      const exact = document.querySelector(`button[data-testid="question-actions-${CSS.escape(item.question_id)}"]`);
      if (exact && isVisible(exact)) {
        return { btn: exact, uuid: item.question_id };
      }
    }

    const targetQ = normText(item.pregunta);
    const targetP = normText(item.producto);
    if (!targetQ) return null;

    let best = null;
    let bestScore = -1;
    for (const row of document.querySelectorAll("table tbody tr")) {
      const btn = row.querySelector('button[aria-label="Acciones de la pregunta"]');
      if (!btn || !isVisible(btn)) continue;
      const tds = row.querySelectorAll("td");
      if (tds.length < 2) continue;

      const prodTxt = normText(tds[0].innerText);
      const pregTxt = normText(tds[1].innerText);
      if (pregTxt.includes(targetQ)) {
        let score = 1;
        if (targetP && prodTxt.includes(targetP)) score += 2;
        if (score > bestScore) {
          bestScore = score;
          const tid = btn.getAttribute("data-testid") || "";
          const uuid = tid.startsWith("question-actions-") ? tid.slice("question-actions-".length) : "";
          best = { btn, uuid };
        }
      }
    }
    return best;
  }

  function closeModalIfOpen() {
    const cancel = document.querySelector('button[data-testid="answer-question-cancel"]');
    if (cancel && isVisible(cancel)) {
      cancel.click();
    }
  }

  async function publishReplyInDOM(item) {
    const respuesta = cleanText(item.respuesta_manual).slice(0, 500);
    if (!respuesta) return false;

    await ensurePendingTabLoaded();
    const match = findActionsButtonForItem(item);
    if (!match) {
      console.warn("[CasheaExt] No se encontró en Pendientes la pregunta:", item.hash);
      return false;
    }

    try {
      // 1. Abrir menú de tres puntos (Radix UI)
      clickRadixTrigger(match.btn);
      await sleep(350);

      // 2. Clic en "Responder" dentro del menú
      let answerMenuItem = match.uuid
        ? await waitForSelector(`[data-testid="question-answer-${CSS.escape(match.uuid)}"]`, 2500)
        : null;

      if (!answerMenuItem) {
        const menuItems = Array.from(document.querySelectorAll('[role="menu"] [role="menuitem"], [role="menuitem"]'));
        answerMenuItem = menuItems.find((el) => isVisible(el) && /^responder$/i.test(cleanText(el.innerText)));
      }

      if (!answerMenuItem) {
        console.error("[CasheaExt] No apareció la opción 'Responder' en el menú.");
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        return false;
      }

      answerMenuItem.click();

      // 3. Esperar textarea exacto del modal (evita el textarea oculto de Intercom)
      const textarea = await waitForSelector('textarea[data-testid="answer-question-textarea"], #answer-question-textarea', 5000);
      if (!textarea) {
        console.error("[CasheaExt] No apareció #answer-question-textarea.");
        return false;
      }

      setReactTextareaValue(textarea, respuesta);
      await sleep(300);

      // 4. Esperar a que el botón submit se habilite y hacer clic
      const submitBtn = await waitForSelector('button[data-testid="answer-question-submit"]', 3000);
      if (!submitBtn) {
        console.error("[CasheaExt] No se encontró button[data-testid='answer-question-submit'].");
        closeModalIfOpen();
        return false;
      }

      for (let i = 0; i < 15; i++) {
        if (!submitBtn.disabled) break;
        await sleep(200);
      }
      if (submitBtn.disabled) {
        console.error("[CasheaExt] El botón Responder siguió deshabilitado.");
        closeModalIfOpen();
        return false;
      }

      submitBtn.click();

      // 5. Confirmar que el modal se cerró tras el envío
      const closed = await waitForHidden('textarea[data-testid="answer-question-textarea"], #answer-question-textarea', 10000);
      if (!closed) {
        console.warn("[CasheaExt] El modal no se cerró automáticamente tras enviar.");
        closeModalIfOpen();
        return false;
      }

      return true;
    } catch (err) {
      console.error("[CasheaExt] Error publicando respuesta:", err);
      closeModalIfOpen();
      return false;
    }
  }

  async function reportQuestionInDOM(item) {
    const motivo = cleanText(item.reporte_motivo || "Otro");
    const detalle = cleanText(item.reporte_detalle || "").slice(0, 500);
    await ensurePendingTabLoaded();
    const match = findActionsButtonForItem(item);
    if (!match) return false;

    try {
      clickRadixTrigger(match.btn);
      await sleep(350);

      let reportItem = match.uuid
        ? await waitForSelector(`[data-testid="question-report-${CSS.escape(match.uuid)}"]`, 2500)
        : null;
      if (!reportItem) {
        reportItem = Array.from(document.querySelectorAll('[role="menu"] [role="menuitem"], [role="menuitem"]'))
          .find((el) => isVisible(el) && /^reportar$/i.test(cleanText(el.innerText)));
      }
      if (!reportItem) {
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        return false;
      }

      reportItem.click();
      await sleep(450);

      const combo = document.querySelector('button[role="combobox"]');
      if (combo && isVisible(combo)) {
        clickRadixTrigger(combo);
        await sleep(300);
        const opts = Array.from(document.querySelectorAll('[role="option"]'));
        const chosen = opts.find((o) => normText(o.innerText).includes(normText(motivo))) || opts[0];
        if (chosen) chosen.click();
        await sleep(250);
      }

      if (detalle) {
        const ta = Array.from(document.querySelectorAll("textarea")).find((t) => isVisible(t) && t.id !== "intercom-composer");
        if (ta) setReactTextareaValue(ta, detalle);
      }

      const submitBtn = Array.from(document.querySelectorAll("button"))
        .find((b) => isVisible(b) && normText(b.innerText).includes("reportar y eliminar"));
      if (!submitBtn) return false;
      for (let i = 0; i < 12; i++) {
        if (!submitBtn.disabled) break;
        await sleep(200);
      }
      if (submitBtn.disabled) return false;
      submitBtn.click();
      await sleep(1500);
      return true;
    } catch (err) {
      console.error("[CasheaExt] Error reportando pregunta:", err);
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return false;
    }
  }

  // ---------------------------------------------------------------------------
  // Ciclo principal de sincronización
  // ---------------------------------------------------------------------------

  async function reportStatus(estado, mensaje, extra = {}) {
    await apiRequest("POST", "/api/estado_bot", {
      estado,
      mensaje,
      ultima_revision: new Date().toISOString(),
      forzar_revision: false,
      ...extra,
    });
  }

  async function runCycle(manualTrigger = false) {
    if (isRunningCycle) return;

    const settings = await getSettings();
    if (!settings.enabled && !manualTrigger) {
      updatePill("#9ca3af", "Cashea Bot · Pausado");
      return;
    }

    const pathLower = location.pathname.toLowerCase();
    if (pathLower.includes("/login")) {
      updatePill("#f59e0b", "Cashea Bot · Inicia sesión");
      await reportStatus("requiere_login", "Inicia sesión en tu pestaña de Chrome de Cashea Merchants.");
      return;
    }

    if (!pathLower.includes("/preguntas")) {
      updatePill("#60a5fa", "Cashea Bot · Ir a Preguntas");
      return;
    }

    if (isModalOrInputBusy()) {
      return;
    }

    isRunningCycle = true;
    lastFullCycleAt = Date.now();
    updatePill("#facc15", "Cashea Bot · Sincronizando...");

    try {
      // Refresco suave de la pestaña de Cashea cada 10 min (y captura historial de Respondidas)
      let answeredItems = [];
      if (settings.autoRefreshList && (manualTrigger || Date.now() - lastSpaRefreshAt >= SPA_REFRESH_MS)) {
        answeredItems = await refreshCasheaListSoftly();
        lastSpaRefreshAt = Date.now();
      }

      await ensurePendingTabLoaded();

      // 1. Consultar estado actual en FastAPI
      const listResp = await apiRequest("GET", "/api/preguntas");
      if (!listResp.ok || !Array.isArray(listResp.data)) {
        updatePill("#ef4444", "Sin conexión a servidor :8000");
        return;
      }

      let preguntasBackend = listResp.data;

      // 2. Publicar respuestas pendientes (estado === "lista_para_enviar")
      const aPublicar = preguntasBackend.filter(
        (p) => p && p.estado === "lista_para_enviar" && cleanText(p.respuesta_manual).length > 0
      );

      let publicadasEnCiclo = 0;
      for (const item of aPublicar) {
        updatePill("#3b82f6", "Cashea Bot · Publicando...");
        const ok = await publishReplyInDOM(item);
        if (ok) {
          await apiRequest("POST", "/api/marcar_publicada", { hash: item.hash });
          publicadasEnCiclo += 1;
          await sleep(1200);
        }
      }

      const aReportar = preguntasBackend.filter((p) => p && p.estado === "lista_para_reportar");
      for (const item of aReportar) {
        updatePill("#b61f16", "Cashea Bot · Reportando...");
        const ok = await reportQuestionInDOM(item);
        if (ok) {
          await apiRequest("POST", "/api/marcar_reportada", { hash: item.hash });
          publicadasEnCiclo += 1;
          await sleep(1200);
        }
      }

      if (publicadasEnCiclo > 0) {
        const refreshed = await apiRequest("GET", "/api/preguntas");
        if (refreshed.ok && Array.isArray(refreshed.data)) {
          preguntasBackend = refreshed.data;
        }
      }

      // 3. Extraer preguntas visibles en tabla de Pendientes (y completar imagen_url si faltaba en alguna)
      const byHash = new Map(preguntasBackend.filter((p) => p && p.hash).map((p) => [p.hash, p]));
      const domItems = extractPendingQuestionsFromDOM();

      const loteNuevo = [];
      const batchHashes = new Set();

      for (const raw of domItems) {
        const h = await sha256Short(raw.producto, raw.pregunta);
        const existente = byHash.get(h);
        const faltaImagen = Boolean(existente && !existente.imagen_url && raw.imagen_url);
        if ((existente && !faltaImagen) || batchHashes.has(h)) continue;
        batchHashes.add(h);
        loteNuevo.push({
          hash: h,
          question_id: raw.question_id,
          producto: raw.producto,
          sku: raw.sku,
          cliente: raw.cliente,
          imagen_url: raw.imagen_url || "",
          pregunta: raw.pregunta,
          fecha: raw.fecha,
          categoria: "otro",
          borrador_ia: "",
          estado: "pendiente",
          respuesta_manual: "",
        });
      }

      let insertadas = 0;
      if (loteNuevo.length > 0) {
        const postResp = await apiRequest("POST", "/api/nuevas", loteNuevo);
        if (postResp.ok && postResp.data) {
          insertadas = Number(postResp.data.insertadas || 0);
        }
      }

      // Sincronizar también preguntas ya respondidas en Cashea (sin disparar alertas)
      if (answeredItems.length > 0) {
        const loteResp = [];
        for (const a of answeredItems) {
          const h = await sha256Short(a.producto, a.pregunta);
          if (byHash.has(h) || batchHashes.has(h)) continue;
          batchHashes.add(h);
          loteResp.push({
            hash: h,
            question_id: a.question_id,
            producto: a.producto,
            sku: a.sku,
            cliente: "",
            imagen_url: a.imagen_url || "",
            pregunta: a.pregunta,
            fecha: a.fecha,
            categoria: "otro",
            borrador_ia: "",
            respuesta_manual: a.respuesta_manual,
            respuesta_fecha: a.respuesta_fecha,
            estado: "publicada",
          });
        }
        if (loteResp.length > 0) {
          await apiRequest("POST", "/api/nuevas", loteResp);
        }
      }

      const resumen =
        insertadas > 0
          ? `Conectado (Chrome) · ${insertadas} nueva(s) pregunta(s) enviadas al móvil.`
          : publicadasEnCiclo > 0
            ? `Conectado (Chrome) · ${publicadasEnCiclo} respuesta(s) publicada(s) en Cashea.`
            : `Conectado (Chrome) · ${domItems.length} pendiente(s) en pantalla.`;

      await reportStatus("activo", resumen);
      updatePill("#22c55e", `Cashea Bot · Activo (${domItems.length})`);
    } catch (err) {
      console.error("[CasheaExt] Error en ciclo:", err);
      updatePill("#ef4444", "Cashea Bot · Error (reintentando)");
    } finally {
      isRunningCycle = false;
    }
  }

  function isWithinActiveHours(inicioStr = "08:00", finStr = "00:00") {
    const parseMin = (s, defVal) => {
      const p = String(s || "").split(":");
      const h = parseInt(p[0], 10);
      const m = parseInt(p[1] || "0", 10);
      return Number.isFinite(h) && Number.isFinite(m) ? Math.min(1440, h * 60 + m) : defVal;
    };
    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    const ini = parseMin(inicioStr, 480);
    let fin = parseMin(finStr, 1440);
    if (fin === 0 && ini > 0) fin = 1440;
    if (ini === fin) return true;
    return ini < fin ? nowMin >= ini && nowMin < fin : nowMin >= ini || nowMin < fin;
  }

  async function tick() {
    if (isRunningCycle) return;
    ensurePill();

    const pathLower = location.pathname.toLowerCase();

    if (pathLower.includes("/login")) {
      updatePill("#f59e0b", "Cashea Bot · Inicia sesión");
      if (lastReportedPath !== "login") {
        lastReportedPath = "login";
        await reportStatus("requiere_login", "Inicia sesión en tu pestaña de Google Chrome de Cashea Merchants.");
      }
      return;
    }

    const statusResp = await apiRequest("GET", "/api/estado_bot");
    if (!statusResp.ok) {
      updatePill("#ef4444", "Sin conexión a servidor :8000");
      return;
    }

    const forced = Boolean(statusResp.data && statusResp.data.forzar_revision);

    if (!pathLower.includes("/preguntas")) {
      updatePill("#60a5fa", "Cashea Bot · Ir a Preguntas");
      if (forced) {
        // El usuario pulsó 'Revisar ahora' desde el dashboard: abrir /preguntas automáticamente
        const link = document.querySelector('a[href="/preguntas"]');
        if (link) {
          link.click();
        } else {
          location.href = "https://merchants.cashea.app/preguntas";
        }
        return;
      }
      if (lastReportedPath !== "home") {
        lastReportedPath = "home";
        await reportStatus(
          "activo",
          "Sesión iniciada en Chrome. Abre 'Preguntas' en Chrome o pulsa 'Revisar ahora' para sincronizar."
        );
      }
      return;
    }

    const justArrivedAtPreguntas = lastReportedPath !== "preguntas";
    lastReportedPath = "preguntas";
    const cfgResp = await apiRequest("GET", "/api/config");
    const hIni = (cfgResp.ok && cfgResp.data && cfgResp.data.horario_inicio) || "08:00";
    const hFin = (cfgResp.ok && cfgResp.data && cfgResp.data.horario_fin) || "00:00";
    const inHours = isWithinActiveHours(hIni, hFin);
    const due = inHours && Date.now() - lastFullCycleAt >= FULL_CYCLE_MS;

    if (justArrivedAtPreguntas || forced || due) {
      await runCycle(justArrivedAtPreguntas || forced);
    } else if (!inHours) {
      updatePill("#9ca3af", `Cashea Bot · Pausa (${hIni}-${hFin})`);
    }
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message && message.type === "SYNC_NOW") {
      runCycle(true).then(() => sendResponse({ ok: true }));
      return true;
    }
    return false;
  });

  // Arranque inicial + latido cada 5 segundos
  setTimeout(() => {
    ensurePill();
    runCycle(false);
  }, 2000);
  setInterval(tick, CHECK_FORCE_MS);
})();
