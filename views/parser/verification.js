import { submitLoginVerification } from "./api.js";
import { byId, makeElement, t } from "./ui.js";

export function setupVerification(payload, onChange) {
  const widget = byId("login-verification-widget");
  const start = byId("start-login-verification");
  const error = byId("login-verification-error");
  const state = { active: Boolean(payload.available && payload.id), close };
  let closed = false;
  let pending = false;
  let channel;
  let timer;

  function clearWidget() {
    clearTimeout(timer);
    channel?.port1.close();
    start.onclick = null;
    start.hidden = true;
    widget.replaceChildren();
  }

  function close() {
    closed = true;
    clearWidget();
    error.hidden = true;
    error.textContent = "";
  }

  function showError(message) {
    error.textContent = message || t("verificationFailed");
    error.hidden = false;
  }

  function failed(message) {
    state.active = false;
    clearWidget();
    showError(message);
  }

  async function submit(result, done) {
    if (closed || pending || !state.active) return;
    pending = true;
    error.hidden = true;
    let outcome;
    try {
      outcome = await submitLoginVerification(payload.id, result);
    } catch (reason) {
      if (closed) return;
      if (reason?.message === "verificationExpired") {
        failed(t("verificationExpired"));
        onChange();
        return;
      }
    }
    if (closed) return;
    if (outcome?.success) {
      clearWidget();
      widget.textContent = t("verificationPending");
      return;
    }
    pending = false;
    if (!outcome?.sent) showError(outcome?.message);
    done(outcome);
  }

  function setupSms() {
    const length = Number.isInteger(payload.length) && payload.length > 0
      ? Math.min(payload.length, 8) : 6;
    const form = makeElement("form", "sms-verification");
    const hint = makeElement("p", "sms-verification-hint");
    hint.textContent = payload.message || (payload.mobile
      ? t("smsCodeSentTo").replace("{mobile}", payload.mobile) : t("smsCodeHint"));
    const row = makeElement("div", "sms-verification-row");
    const input = makeElement("input", "sms-verification-input");
    input.type = "text";
    input.inputMode = "numeric";
    input.autocomplete = "one-time-code";
    input.maxLength = length;
    input.placeholder = t("smsCodePlaceholder").replace("{length}", length);
    input.setAttribute("aria-label", t("smsCodeLabel"));
    const verify = makeElement("button", "button platform-primary sms-verification-submit", t("smsCodeVerify"));
    verify.type = "submit";
    const resend = makeElement("button", "button sms-verification-resend", t("smsCodeResend"));
    resend.type = "button";
    row.append(input, verify);
    form.append(hint, row, resend);
    widget.replaceChildren(form);
    input.addEventListener("input", () => {
      input.value = input.value.replace(/\D/g, "").slice(0, length);
    });
    function send(value) {
      if (pending || closed) return;
      input.disabled = verify.disabled = resend.disabled = true;
      if (value === "resend") resend.textContent = t("smsCodeResending");
      void submit(value, (outcome) => {
        input.disabled = verify.disabled = resend.disabled = false;
        resend.textContent = t("smsCodeResend");
        if (outcome?.sent) {
          hint.textContent = outcome.message || t("smsCodeSent");
          input.value = "";
        }
        input.focus();
        input.select();
      });
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (input.value.length !== length || !/^\d+$/.test(input.value)) {
        showError(t("smsCodeInvalid").replace("{length}", length));
        input.focus();
        return;
      }
      send(input.value);
    });
    resend.addEventListener("click", () => send("resend"));
    input.focus();
  }

  function setupCaptcha(scripts) {
    const frame = makeElement("iframe", "login-captcha");
    frame.title = t("verificationPrompt");
    frame.sandbox = "allow-scripts";
    frame.referrerPolicy = "no-referrer";
    frame.srcdoc = `<meta name="referrer" content="no-referrer"><style>body { margin: 0; }</style>
      <div id="widget"></div><script>(${runCaptcha.toString()})();</script>`;
    channel = new MessageChannel();
    const port = channel.port1;
    let needsRefresh = false;
    function unavailable() {
      if (closed || !state.active || pending) return;
      failed();
      onChange();
    }
    timer = setTimeout(unavailable, 35000);
    frame.addEventListener("load", () => {
      frame.contentWindow.postMessage({ scripts }, "*", [channel.port2]);
    }, { once: true });
    port.onmessage = ({ data }) => {
      if (closed || !state.active || pending) return;
      if (data?.failed) return unavailable();
      if (data?.ready) {
        clearTimeout(timer);
        start.disabled = false;
        return;
      }
      if (typeof data?.ticket !== "string" || !data.ticket.trim()) return showError();
      start.disabled = true;
      void submit(data.ticket, (outcome) => {
        start.disabled = false;
        if (outcome?.captcha_accepted) {
          needsRefresh = true;
          port.postMessage("hide");
          frame.hidden = true;
        }
      });
    };
    start.hidden = false;
    start.disabled = true;
    start.onclick = () => {
      error.hidden = true;
      frame.hidden = false;
      if (needsRefresh) port.postMessage("refresh");
      needsRefresh = false;
      port.postMessage("show");
    };
    widget.replaceChildren(frame);
  }

  if (!state.active) failed(payload.error);
  else if (payload.kind === "sms_code") setupSms();
  else if (payload.kind === "zhihu_captcha" && Array.isArray(payload.scripts)
      && payload.scripts.length === 2 && payload.scripts.every(validScript)) {
    setupCaptcha(payload.scripts);
  } else failed();
  return state;
}

function validScript(src) {
  try {
    const url = new URL(src);
    return url.protocol === "https:" && !url.username && !url.password
      && ["cstaticdun.126.net", "captcha.zhihu.com"].includes(url.host);
  } catch {
    return false;
  }
}

function runCaptcha() {
  const widget = document.getElementById("widget");
  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = src;
      script.async = true;
      script.referrerPolicy = "no-referrer";
      const timer = setTimeout(() => {
        script.remove();
        reject(new Error("timeout"));
      }, 15000);
      script.addEventListener("load", () => {
        clearTimeout(timer);
        script.remove();
        resolve();
      }, { once: true });
      script.addEventListener("error", () => {
        clearTimeout(timer);
        script.remove();
        reject(new Error("script"));
      }, { once: true });
      document.head.append(script);
    });
  }
  function installSandboxCompatibility() {
    let sandboxed = false;
    try {
      void document.cookie;
    } catch {
      sandboxed = true;
      // The verification frame is sandboxed without
      // allow-same-origin, so document.cookie throws SecurityError there.
      const jar = new Map();
      Object.defineProperty(document, "cookie", {
        configurable: true,
        get() {
          return [...jar.entries()].map(([name, value]) => `${name}=${value}`).join("; ");
        },
        set(raw) {
          String(raw).split(";").forEach((part, index) => {
            const item = part.trim();
            if (!item) return;
            if (index > 0 && /^(max-age\s*=\s*0|expires\s*=\s*thu,\s*01\s*jan\s*1970)/i.test(item)) {
              return;
            }
            const eq = item.indexOf("=");
            if (eq <= 0) return;
            const name = item.slice(0, eq).trim();
            const value = item.slice(eq + 1).trim();
            jar.set(name, value);
          });
        },
      });
    }
    if (!sandboxed) return;
    try {
      const iframeWindow = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, "contentWindow");
      const iframeDocument = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, "contentDocument");
      if (!iframeWindow?.get || !iframeDocument?.get) return;
      // The captcha widget keeps native helpers in an about:blank child frame.
      // In an opaque-origin sandbox that child frame is cross-origin, so route
      // its window/document access to the current plugin page instead.
      Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", {
        configurable: true,
        get() {
          if (this.id === "NECaptchaSafeWindow") return window;
          return iframeWindow.get.call(this);
        },
      });
      Object.defineProperty(HTMLIFrameElement.prototype, "contentDocument", {
        configurable: true,
        get() {
          if (this.id === "NECaptchaSafeWindow") return document;
          return iframeDocument.get.call(this);
        },
      });
    } catch {}
  }
  function extractVerificationTicket(result) {
    // Zhihu's anti-crawl flow submits JSON.stringify(result.result) where
    // result.result is the NECaptcha payload object ({ validate: "..." });
    // ZS_CAP wraps onVerify(null, { validate }) as { type: "ne", result: {...} }.
    const value = result && typeof result === "object" && "result" in result
      ? result.result : result;
    if (typeof value === "string") return value.trim();
    if (value && typeof value === "object") {
      const serialized = JSON.stringify(value);
      return serialized && serialized !== "{}" ? serialized : "";
    }
    return "";
  }

  window.addEventListener("message", async (event) => {
    if (event.source !== parent || event.ports.length !== 1) return;
    const port = event.ports[0];
    try {
      installSandboxCompatibility();
      for (const src of event.data.scripts) await loadScript(src);
      const handle = await window.ZS_CAP.init({
        element: widget,
        enableClose: true,
        callback: (result) => port.postMessage({ ticket: extractVerificationTicket(result) }),
      });
      port.onmessage = ({ data }) => {
        if (data === "hide") handle?.close?.();
        if (data === "refresh") handle?.refresh?.();
        if (data === "show") handle?.show?.();
      };
      handle?.show?.();
      port.postMessage({ ready: true });
    } catch {
      port.postMessage({ failed: true });
    }
  }, { once: true });
}
