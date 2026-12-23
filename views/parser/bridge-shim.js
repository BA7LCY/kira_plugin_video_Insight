/* KiraAI 插件页桥接：把上游页面使用的 AstrBotPluginView 接口适配到宿主 PluginPageContext。 */
(function () {
  "use strict";

  const sdk = window.PluginPageContext;
  const pathMatch = window.location.pathname.match(/\/page\/plugin\/([^/]+)\//);
  const pluginId = pathMatch ? decodeURIComponent(pathMatch[1]) : "video-insight";
  const handlers = [];
  const translations = new Map();
  const subscriptions = new Map();
  let subscriptionCounter = 0;
  let currentContext = null;
  let readyResolve;
  const readyPromise = new Promise((resolve) => { readyResolve = resolve; });

  function normalizeLocale(value) {
    const locale = String(value || "").toLowerCase();
    if (locale.startsWith("zh")) return "zh-CN";
    if (locale.startsWith("en")) return "en-US";
    return "";
  }

  function normalizeContext(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    const locale = normalizeLocale(source.locale)
      || normalizeLocale(document.documentElement.lang)
      || normalizeLocale(navigator.language)
      || "zh-CN";
    const isDark = typeof source.isDark === "boolean"
      ? source.isDark
      : window.matchMedia?.("(prefers-color-scheme: dark)").matches === true;
    return {
      ...source,
      pluginId: source.pluginId || pluginId,
      pageRoute: source.pageRoute || "parser/",
      locale,
      isDark,
    };
  }

  function applyContext(raw) {
    currentContext = normalizeContext(raw);
    document.documentElement.dataset.theme = currentContext.isDark ? "dark" : "light";
    document.documentElement.lang = currentContext.locale;
  }

  async function loadTranslations(locale) {
    if (translations.has(locale)) return translations.get(locale);
    let data = {};
    try {
      const response = await fetch(`./i18n/${encodeURIComponent(locale)}.json`, {
        credentials: "same-origin",
      });
      if (response.ok) data = await response.json();
    } catch (_) {
      // 翻译加载失败时退回键名，页面仍可使用。
    }
    translations.set(locale, data);
    return data;
  }

  function notifyHandlers() {
    for (const handler of [...handlers]) {
      try { handler(currentContext); } catch (error) { console.error(error); }
    }
  }

  async function initialize() {
    let raw = sdk?.getContext?.() || null;
    if (!raw && window.parent !== window && sdk?.ready) {
      raw = await Promise.race([
        sdk.ready().catch(() => null),
        new Promise((resolve) => setTimeout(() => resolve(null), 1500)),
      ]);
    }
    applyContext(raw || {});
    await loadTranslations(currentContext.locale);
    const latest = sdk?.getContext?.() || raw;
    if (latest) applyContext(latest);
    sdk?.onContext?.((next) => {
      const nextLocale = normalizeLocale(next?.locale);
      const localeChanged = Boolean(nextLocale && nextLocale !== currentContext?.locale);
      applyContext(next);
      const done = () => notifyHandlers();
      if (localeChanged) loadTranslations(currentContext.locale).then(done, done);
      else done();
    });
    readyResolve(currentContext);
  }
  void initialize();

  function ready() {
    return readyPromise;
  }

  function onContext(handler) {
    if (typeof handler !== "function") return () => {};
    handlers.push(handler);
    if (currentContext) {
      queueMicrotask(() => {
        if (handlers.includes(handler)) {
          try { handler(currentContext); } catch (error) { console.error(error); }
        }
      });
    }
    return () => {
      const index = handlers.indexOf(handler);
      if (index >= 0) handlers.splice(index, 1);
    };
  }

  function lookup(source, keyPath) {
    return String(keyPath).split(".").reduce(
      (value, key) => (value && typeof value === "object" ? value[key] : undefined),
      source,
    );
  }

  function t(keyPath, fallback) {
    const data = currentContext ? translations.get(currentContext.locale) : null;
    const value = lookup(data || {}, keyPath);
    return typeof value === "string" ? value : (fallback ?? keyPath);
  }

  function apiUrl(endpoint, params) {
    const normalized = String(endpoint).replace(/^\/+/, "");
    let url = `/api/plugin/${encodeURIComponent(pluginId)}/${normalized}`;
    if (params && typeof params === "object") {
      const search = new URLSearchParams();
      for (const [key, value] of Object.entries(params)) {
        if (value !== undefined && value !== null) search.set(key, String(value));
      }
      const query = search.toString();
      if (query) url += `?${query}`;
    }
    return url;
  }

  function requestHeaders(extra = {}) {
    const headers = { ...extra };
    try {
      const token = window.localStorage.getItem("jwt_token");
      if (token) headers.Authorization = `Bearer ${token}`;
    } catch (_) {
      // 浏览器禁用存储时依赖宿主同源 Cookie。
    }
    return headers;
  }

  async function responseError(response) {
    let detail = "requestFailed";
    try {
      const data = await response.json();
      if (data && typeof data.detail === "string" && data.detail) detail = data.detail;
    } catch (_) {
      // 非 JSON 错误响应使用通用错误码。
    }
    const error = new Error(detail);
    error.status = response.status;
    return error;
  }

  async function requestJson(method, endpoint, options = {}) {
    const init = {
      method,
      credentials: "same-origin",
      headers: requestHeaders(),
    };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    const response = await fetch(apiUrl(endpoint, options.params), init);
    if (!response.ok) throw await responseError(response);
    return response.json();
  }

  function apiGet(endpoint, params) {
    return requestJson("GET", endpoint, { params });
  }

  function apiPost(endpoint, body) {
    return requestJson("POST", endpoint, { body });
  }

  async function download(endpoint, params, filename) {
    const response = await fetch(apiUrl(endpoint, params), {
      credentials: "same-origin",
      headers: requestHeaders(),
    });
    if (!response.ok) throw await responseError(response);
    const blob = await response.blob();
    let name = filename || "download";
    const disposition = response.headers.get("content-disposition") || "";
    const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
    const plain = /filename="?([^";]+)"?/i.exec(disposition);
    if (encoded) {
      try { name = decodeURIComponent(encoded[1]); } catch (_) {}
    } else if (plain) {
      name = plain[1];
    }
    const href = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = href;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  }

  function parseEventBlock(block) {
    const dataLines = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("data:")) dataLines.push(line.slice(5).replace(/^ /, ""));
    }
    if (!dataLines.length) return null;
    const data = dataLines.join("\n");
    let parsed = null;
    try { parsed = JSON.parse(data); } catch (_) {}
    return { data, parsed };
  }

  async function subscribeSSE(endpoint, callbacks = {}, params) {
    const controller = new AbortController();
    const response = await fetch(apiUrl(endpoint, params), {
      credentials: "same-origin",
      headers: requestHeaders({ Accept: "text/event-stream" }),
      signal: controller.signal,
    });
    if (!response.ok) throw await responseError(response);
    if (!response.body) throw new Error("requestFailed");
    const id = `sse-${++subscriptionCounter}`;
    subscriptions.set(id, controller);
    void (async () => {
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
          let boundary;
          while ((boundary = buffer.indexOf("\n\n")) !== -1) {
            const event = parseEventBlock(buffer.slice(0, boundary));
            buffer = buffer.slice(boundary + 2);
            if (!event || controller.signal.aborted) continue;
            try { callbacks.onMessage?.(event); } catch (error) { console.error(error); }
          }
        }
        if (!controller.signal.aborted) callbacks.onClose?.();
      } catch (error) {
        if (!controller.signal.aborted) callbacks.onError?.(error);
      } finally {
        subscriptions.delete(id);
        try { reader.releaseLock(); } catch (_) {}
      }
    })();
    return id;
  }

  async function unsubscribeSSE(id) {
    const controller = subscriptions.get(id);
    if (!controller) return;
    subscriptions.delete(id);
    controller.abort();
  }

  window.AstrBotPluginView = {
    ready,
    onContext,
    t,
    apiGet,
    apiPost,
    download,
    subscribeSSE,
    unsubscribeSSE,
  };
})();
