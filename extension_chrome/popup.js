const DEFAULT_SERVER_URL = "http://127.0.0.1:8000";

const serverStatus = document.getElementById("serverStatus");
const botMsg = document.getElementById("botMsg");
const serverUrlInput = document.getElementById("serverUrl");
const enabledToggle = document.getElementById("enabledToggle");
const autoRefreshToggle = document.getElementById("autoRefreshToggle");
const feedbackMsg = document.getElementById("feedbackMsg");

function apiRequest(method, path, body) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: "API_REQUEST", method, path, body }, (resp) => {
      resolve(resp || { ok: false, error: "Sin respuesta" });
    });
  });
}

async function saveSettings() {
  const serverUrl = (serverUrlInput.value || DEFAULT_SERVER_URL).trim().replace(/\/+$/, "");
  await chrome.storage.local.set({
    serverUrl,
    enabled: enabledToggle.checked,
    autoRefreshList: autoRefreshToggle.checked,
  });
  feedbackMsg.textContent = "Preferencias guardadas.";
  setTimeout(() => { feedbackMsg.textContent = ""; }, 1800);
}

async function refreshStatus() {
  const [stResp, pResp] = await Promise.all([
    apiRequest("GET", "/api/estado_bot"),
    apiRequest("GET", "/api/preguntas"),
  ]);

  if (stResp.ok && pResp.ok) {
    serverStatus.className = "status-pill ok";
    serverStatus.textContent = "Conectado";
    const pendientes = Array.isArray(pResp.data)
      ? pResp.data.filter((x) => x.estado === "pendiente" || x.estado === "lista_para_enviar").length
      : 0;
    const msg = (stResp.data && stResp.data.mensaje) || "Servidor listo.";
    botMsg.textContent = `${msg} (${pendientes} en dashboard)`;
  } else {
    serverStatus.className = "status-pill err";
    serverStatus.textContent = "Sin servidor";
    botMsg.textContent = "Enciende servidor.py en tu PC para sincronizar con el móvil.";
  }
}

async function init() {
  const stored = await chrome.storage.local.get({
    serverUrl: DEFAULT_SERVER_URL,
    enabled: true,
    autoRefreshList: true,
  });
  serverUrlInput.value = stored.serverUrl;
  enabledToggle.checked = stored.enabled;
  autoRefreshToggle.checked = stored.autoRefreshList;
  await refreshStatus();
}

serverUrlInput.addEventListener("change", async () => {
  await saveSettings();
  await refreshStatus();
});
enabledToggle.addEventListener("change", saveSettings);
autoRefreshToggle.addEventListener("change", saveSettings);

document.getElementById("btnSyncNow").addEventListener("click", async () => {
  feedbackMsg.textContent = "Sincronizando pestaña de Cashea...";
  const tabs = await chrome.tabs.query({ url: "https://merchants.cashea.app/*" });
  if (!tabs.length) {
    feedbackMsg.textContent = "Abre primero https://merchants.cashea.app/preguntas";
    return;
  }
  chrome.tabs.sendMessage(tabs[0].id, { type: "SYNC_NOW" }, async () => {
    await refreshStatus();
    feedbackMsg.textContent = "Sincronización ejecutada.";
    setTimeout(() => { feedbackMsg.textContent = ""; }, 2000);
  });
});

document.getElementById("btnOpenDashboard").addEventListener("click", () => {
  const url = (serverUrlInput.value || DEFAULT_SERVER_URL).trim().replace(/\/+$/, "");
  chrome.tabs.create({ url });
});

document.getElementById("btnOpenCashea").addEventListener("click", () => {
  chrome.tabs.create({ url: "https://merchants.cashea.app/preguntas" });
});

init();
