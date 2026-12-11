const DEFAULT_SERVER_URL = "http://127.0.0.1:8000";

async function getServerUrl() {
  try {
    const data = await chrome.storage.local.get({ serverUrl: DEFAULT_SERVER_URL });
    return (data.serverUrl || DEFAULT_SERVER_URL).trim().replace(/\/+$/, "");
  } catch (_) {
    return DEFAULT_SERVER_URL;
  }
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  if (message.type === "API_REQUEST") {
    (async () => {
      try {
        const base = await getServerUrl();
        const url = `${base}${message.path}`;
        const init = {
          method: message.method || "GET",
          headers: {
            Accept: "application/json",
          },
          cache: "no-store",
        };
        if (message.body !== undefined) {
          init.headers["Content-Type"] = "application/json; charset=utf-8";
          init.body = JSON.stringify(message.body);
        }

        const resp = await fetch(url, init);
        const text = await resp.text();
        let data = null;
        try {
          data = text ? JSON.parse(text) : null;
        } catch (_) {
          data = text;
        }
        sendResponse({ ok: resp.ok, status: resp.status, data });
      } catch (err) {
        sendResponse({
          ok: false,
          status: 0,
          error: err && err.message ? err.message : String(err),
        });
      }
    })();
    return true;
  }

  return false;
});
