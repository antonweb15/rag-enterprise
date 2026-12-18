// Web widget - Shadow DOM embeddable component (core/channels.md §5).
//
// Features:
// - Shadow DOM encapsulation isolating CSS and DOM from the host site;
// - data-api-url mode handling (ignored in cloud mode, applied in box mode);
// - Two-step Session Handshake (POST /api/v1/widget/session -> JWT);
// - Typed white-label branding (GET /api/v1/widget/config);
// - Streaming chat responses over SSE (POST /api/v1/chat/stream);
// - Interactive suggested questions, citations display, and thumbs feedback.

interface WidgetConfig {
  slug: string;
  tenant_id: string;
  deployment_mode?: string;
  branding: {
    title?: string;
    subtitle?: string;
    logo_url?: string;
    primary_color?: string;
    welcome_message?: string;
    disclaimer?: string;
    suggested_questions?: string[];
  };
  capabilities: {
    supports_streaming: boolean;
    supports_markdown: boolean;
    supports_citations: boolean;
    supports_feedback_buttons: boolean;
  };
}

interface Citation {
  citation_index: number;
  document_title: string;
  source_uri: string;
  page?: number | null;
}

class RagWidgetElement extends HTMLElement {
  private shadow: ShadowRoot;
  private slug: string = "";
  private apiUrl: string = "";
  private hostOrigin: string = "";
  private isBoxMode: boolean = false;
  private sessionToken: string | null = null;
  private config: WidgetConfig | null = null;
  private isOpen: boolean = false;
  private autoOpen: boolean = false;
  private messagesContainer!: HTMLElement;
  private inputField!: HTMLInputElement;

  constructor() {
    super();
    this.shadow = this.attachShadow({ mode: "open" });
  }

  connectedCallback(): void {
    const script = document.currentScript as HTMLScriptElement | null;
    const scriptSlug = script?.getAttribute("data-tenant-slug");
    const scriptApiUrl = script?.getAttribute("data-api-url");
    const scriptMode = script?.getAttribute("data-mode");

    this.slug = this.getAttribute("data-tenant-slug") || scriptSlug || "";
    this.isBoxMode = (this.getAttribute("data-mode") || scriptMode) === "box";
    // Self-hosted chat page bootstrap: a pre-minted session token (post-magic-link / public page)
    // lets the widget skip the anonymous handshake, and data-open opens the window immediately.
    this.sessionToken = this.getAttribute("data-session-token") || null;
    this.autoOpen = this.getAttribute("data-open") === "true";

    this.hostOrigin = window.location.origin;
    const rawApiUrl = this.getAttribute("data-api-url") || scriptApiUrl || this.hostOrigin;

    // Cloud vs Box data-api-url bootstrap hint (core/channels.md §5.2). The
    // authoritative deployment_mode is returned by /api/v1/widget/config and is
    // reconciled in initSession(), so the server always wins over this hint.
    if (this.isBoxMode) {
      this.apiUrl = rawApiUrl;
    } else {
      this.apiUrl = this.hostOrigin;
    }

    this.render();

    if (!this.slug) {
      this.addMessage("bot", "Error: Missing required data-tenant-slug attribute.");
      return;
    }

    this.initSession();
  }

  private render(): void {
    this.shadow.innerHTML = `
      <style>
        :host {
          /* Confessa brand (docs/brand/BRAND.md, final): Aura - warm paper, ink, electric indigo. */
          --rag-primary: #2F2FE0;
          --rag-primary-hover: #2323B8;
          --rag-bg: #FFFFFF;
          --rag-bg-soft: #F5F4F0;
          --rag-text: #0F0F12;
          --rag-muted: #6B6A66;
          --rag-border: #E5E3DD;
          --rag-msg-bot: #F5F4F0;
          --rag-msg-user: #2F2FE0;
          --rag-msg-user-text: #FFFFFF;
          --rag-aura: #B9B5FF;
          --rag-spark: #D4FF3A;
          --rag-serif: "Instrument Serif", Georgia, "Times New Roman", serif;
          font-family: "Geist", "Satoshi", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
          position: fixed;
          bottom: 20px;
          right: 20px;
          z-index: 999999;
          color: var(--rag-text);
        }

        @media (prefers-color-scheme: dark) {
          :host([data-layout="page"]) {
            --rag-primary: #6B6BFF;
            --rag-primary-hover: #8A8AFF;
            --rag-bg: #18181D;
            --rag-bg-soft: #0F0F12;
            --rag-text: #F5F4F0;
            --rag-muted: #A1A1AA;
            --rag-border: #2C2C35;
            --rag-msg-bot: #23232B;
            --rag-msg-user: #6B6BFF;
            --rag-msg-user-text: #FFFFFF;
            --rag-aura: #2F2FE0;
          }
        }

        :host([data-layout="page"]) {
          position: static;
          display: block;
          width: 100%;
          max-width: 760px;
          height: 100%;
          margin: 0 auto;
        }
        :host([data-layout="page"]) .rag-launcher,
        :host([data-layout="page"]) .rag-close-btn { display: none; }
        :host([data-layout="page"]) .rag-window {
          position: static; width: 100%; height: 100%; max-width: none; max-height: none;
          border-radius: 28px;
          box-shadow: 0 30px 80px -30px rgba(47, 47, 224, 0.35);
        }
        :host([data-layout="page"]) .rag-header {
          background: transparent; color: var(--rag-text);
          border-bottom: 1px solid var(--rag-border); padding: 18px 22px;
        }
        :host([data-layout="page"]) .rag-subtitle { color: var(--rag-muted); opacity: 1; }
        :host([data-layout="page"]) .rag-messages { padding: 24px 22px; }
        :host([data-layout="page"]) .rag-msg { font-size: 15px; }

        .rag-launcher {
          width: 58px; height: 58px; border-radius: 46% 54% 50% 50% / 52% 46% 54% 48%;
          background: linear-gradient(140deg, var(--rag-aura), var(--rag-primary));
          color: #FFFFFF; display: flex; align-items: center; justify-content: center;
          cursor: pointer; border: none; font-size: 24px;
          box-shadow: 0 10px 30px -8px rgba(47, 47, 224, 0.55);
          transition: transform 0.2s ease, box-shadow 0.2s ease;
          animation: rag-breathe 4s ease-in-out infinite;
        }
        .rag-launcher:hover { transform: scale(1.06); }
        @keyframes rag-breathe { 50% { transform: scale(1.04); } }
        @media (prefers-reduced-motion: reduce) { .rag-launcher { animation: none; } }

        .rag-window {
          position: fixed; bottom: 92px; right: 20px; width: 380px; height: 580px;
          max-width: calc(100vw - 40px); max-height: calc(100vh - 120px);
          background: var(--rag-bg); border-radius: 22px;
          box-shadow: 0 24px 60px -20px rgba(15, 15, 18, 0.35);
          display: none; flex-direction: column; overflow: hidden;
          border: 1px solid var(--rag-border);
        }
        .rag-window.open { display: flex; }

        .rag-header {
          padding: 16px 18px; background: var(--rag-primary); color: #FFFFFF;
          display: flex; align-items: center; justify-content: space-between;
        }
        .rag-header-content { display: flex; flex-direction: column; }
        .rag-title { font-size: 17px; font-weight: 600; letter-spacing: -0.2px; margin: 0; }
        .rag-subtitle { font-size: 12px; opacity: 0.85; margin-top: 2px; }
        .rag-close-btn {
          background: transparent; border: none; color: inherit; font-size: 18px;
          cursor: pointer; opacity: 0.8; padding: 4px;
        }
        .rag-close-btn:hover { opacity: 1; }

        .rag-messages {
          flex: 1; padding: 16px; overflow-y: auto; display: flex;
          flex-direction: column; gap: 12px; background: var(--rag-bg);
        }
        .rag-msg {
          max-width: 82%; padding: 11px 15px; border-radius: 18px;
          font-size: 14px; line-height: 1.5; word-break: break-word;
        }
        .rag-msg-bot {
          background: var(--rag-msg-bot); color: var(--rag-text);
          align-self: flex-start; border-bottom-left-radius: 6px;
        }
        .rag-msg-user {
          background: var(--rag-msg-user); color: var(--rag-msg-user-text);
          align-self: flex-end; border-bottom-right-radius: 6px;
        }

        .rag-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
        .rag-pill {
          background: var(--rag-bg); border: 1px solid var(--rag-border); color: var(--rag-text);
          padding: 6px 12px; border-radius: 999px; font-size: 12px; cursor: pointer;
          transition: border-color 0.15s ease, color 0.15s ease;
        }
        .rag-pill:hover { border-color: var(--rag-primary); color: var(--rag-primary); }

        .rag-citations {
          font-size: 12px; margin-top: 8px; border-top: 1px solid var(--rag-border);
          padding-top: 6px; color: var(--rag-muted);
        }
        .rag-feedback { display: flex; gap: 8px; margin-top: 6px; }
        .rag-feedback-btn {
          background: transparent; border: 1px solid var(--rag-border); color: var(--rag-muted);
          border-radius: 999px; padding: 2px 10px; cursor: pointer; font-size: 12px;
        }
        .rag-feedback-btn:hover { color: var(--rag-text); border-color: var(--rag-muted); }

        .rag-input-box {
          padding: 12px; display: flex; gap: 8px; background: var(--rag-bg);
          border-top: 1px solid var(--rag-border);
        }
        .rag-input {
          flex: 1; min-width: 0; border: 1px solid var(--rag-border); border-radius: 999px;
          padding: 12px 18px; font: inherit; font-size: 15px; outline: none;
          background: var(--rag-bg-soft); color: var(--rag-text);
          transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }
        .rag-input::placeholder { color: var(--rag-muted); }
        .rag-input:focus {
          border-color: var(--rag-primary);
          box-shadow: 0 0 0 3px color-mix(in srgb, var(--rag-primary) 25%, transparent);
        }
        .rag-send-btn {
          background: var(--rag-primary); color: #FFFFFF; border: none; border-radius: 999px;
          padding: 0 20px; min-height: 44px; font: inherit; font-size: 14px; font-weight: 600;
          cursor: pointer; transition: background 0.15s ease, transform 0.1s ease;
        }
        .rag-send-btn:hover:not(:disabled) { background: var(--rag-primary-hover); }
        .rag-send-btn:active:not(:disabled) { transform: scale(0.97); }
        .rag-send-btn:disabled { opacity: 0.45; cursor: not-allowed; }
      </style>

      <div class="rag-window" id="rag-window">
        <div class="rag-header">
          <div class="rag-header-content">
            <div class="rag-title" id="rag-title">Enterprise Assistant</div>
            <div class="rag-subtitle" id="rag-subtitle">Corporate RAG Search</div>
          </div>
          <button class="rag-close-btn" id="rag-close-btn">✕</button>
        </div>
        <div class="rag-messages" id="rag-messages"></div>
        <div class="rag-input-box">
          <input type="text" class="rag-input" id="rag-input" placeholder="Start typing…" />
          <button class="rag-send-btn" id="rag-send-btn">Send</button>
        </div>
      </div>

      <button class="rag-launcher" id="rag-launcher">💬</button>
    `;

    const launcher = this.shadow.getElementById("rag-launcher") as HTMLButtonElement;
    const closeBtn = this.shadow.getElementById("rag-close-btn") as HTMLButtonElement;
    const windowEl = this.shadow.getElementById("rag-window") as HTMLElement;
    this.messagesContainer = this.shadow.getElementById("rag-messages") as HTMLElement;
    this.inputField = this.shadow.getElementById("rag-input") as HTMLInputElement;
    const sendBtn = this.shadow.getElementById("rag-send-btn") as HTMLButtonElement;

    launcher.addEventListener("click", () => {
      this.isOpen = !this.isOpen;
      windowEl.classList.toggle("open", this.isOpen);
      if (this.isOpen) {
        this.inputField.focus();
      }
    });

    closeBtn.addEventListener("click", () => {
      this.isOpen = false;
      windowEl.classList.remove("open");
    });

    sendBtn.addEventListener("click", () => this.handleSendMessage());
    this.inputField.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        this.handleSendMessage();
      }
    });

    // Self-hosted chat page: open the window on load instead of showing just the launcher.
    if (this.autoOpen) {
      this.isOpen = true;
      windowEl.classList.add("open");
    }
  }

  private async initSession(): Promise<void> {
    try {
      // 1. Fetch Branding Config
      const configRes = await fetch(`${this.apiUrl}/api/v1/widget/config?slug=${encodeURIComponent(this.slug)}`);
      if (configRes.ok) {
        const config = await configRes.json();
        this.config = config;

        // The server is authoritative about Cloud vs Box (core/channels.md §5.2):
        // in saas_cloud any data-api-url override must be ignored.
        if (config.deployment_mode === "saas_cloud" && this.apiUrl !== this.hostOrigin) {
          console.warn("RAG widget: ignoring data-api-url override in saas_cloud mode");
          this.apiUrl = this.hostOrigin;
        }

        this.applyBranding();
      }

      // A pre-minted token (self-hosted chat page / post-magic-link) already authorises the
      // session, so the anonymous handshake - refused for private chat pages - is skipped.
      if (this.sessionToken) {
        return;
      }

      // 2. Handshake session token
      if (!(await this.refreshSessionToken())) {
        this.addMessage("bot", "Error initializing widget session. Please check allowed origins.");
      }
    } catch {
      this.addMessage("bot", "Cannot connect to RAG server.");
    }
  }

  private async refreshSessionToken(): Promise<boolean> {
    try {
      const sessionRes = await fetch(`${this.apiUrl}/api/v1/widget/session`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug: this.slug, auth_mode: "anonymous" }),
      });
      if (sessionRes.ok) {
        const sessionData = await sessionRes.json();
        this.sessionToken = sessionData.session_token;
        return true;
      }
    } catch {
      // fall through to failure
    }
    return false;
  }

  private applyBranding(): void {
    if (!this.config) return;
    const { branding } = this.config;

    if (branding.title) {
      const titleEl = this.shadow.getElementById("rag-title");
      if (titleEl) titleEl.textContent = branding.title;
    }

    if (branding.subtitle) {
      const subEl = this.shadow.getElementById("rag-subtitle");
      if (subEl) subEl.textContent = branding.subtitle;
    }

    if (branding.primary_color) {
      this.style.setProperty("--rag-primary", branding.primary_color);
      this.style.setProperty("--rag-msg-user", branding.primary_color);
    }

    if (branding.welcome_message) {
      this.addMessage("bot", branding.welcome_message, undefined, branding.suggested_questions);
    }
  }

  private addMessage(
    sender: "bot" | "user",
    text: string,
    citations?: Citation[],
    suggestedQuestions?: string[],
    traceId?: string
  ): HTMLElement {
    const msgEl = document.createElement("div");
    msgEl.className = `rag-msg rag-msg-${sender}`;
    msgEl.textContent = text;
    if (traceId) {
      msgEl.setAttribute("data-trace-id", traceId);
    }

    if (citations && citations.length > 0) {
      const citEl = document.createElement("div");
      citEl.className = "rag-citations";
      citEl.textContent = "Источники: " + citations.map((c) => {
        const loc = c.page != null ? `, стр. ${c.page}` : "";
        return `[${c.citation_index}] ${c.document_title}${loc}`;
      }).join(", ");
      msgEl.appendChild(citEl);
    }

    if (sender === "bot" && this.config?.capabilities.supports_feedback_buttons) {
      const fbContainer = document.createElement("div");
      fbContainer.className = "rag-feedback";
      fbContainer.innerHTML = `
        <button class="rag-feedback-btn" data-action="up" title="Helpful">👍</button>
        <button class="rag-feedback-btn" data-action="down" title="Not helpful">👎</button>
      `;
      fbContainer.querySelectorAll<HTMLButtonElement>(".rag-feedback-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const action = btn.getAttribute("data-action");
          fbContainer.innerHTML = `<span style="font-size:11px;color:var(--rag-muted);">Feedback sent (${action === "up" ? "👍" : "👎"})</span>`;
        });
      });
      msgEl.appendChild(fbContainer);
    }

    if (suggestedQuestions && suggestedQuestions.length > 0) {
      const pillsContainer = document.createElement("div");
      pillsContainer.className = "rag-pills";
      suggestedQuestions.forEach((q) => {
        const pill = document.createElement("button");
        pill.className = "rag-pill";
        pill.textContent = q;
        pill.addEventListener("click", () => {
          this.inputField.value = q;
          this.handleSendMessage();
        });
        pillsContainer.appendChild(pill);
      });
      msgEl.appendChild(pillsContainer);
    }

    this.messagesContainer.appendChild(msgEl);
    this.messagesContainer.scrollTop = this.messagesContainer.scrollHeight;
    return msgEl;
  }

  private async handleSendMessage(): Promise<void> {
    const text = this.inputField.value.trim();
    if (!text || !this.sessionToken) return;

    this.inputField.value = "";
    this.addMessage("user", text);

    const botMsgEl = this.addMessage("bot", "Thinking...");

    try {
      const status = await this.sendAndStream(botMsgEl, text);

      // Session token expired (TTL 3600s): re-handshake once and retry the same message.
      if (status === 401) {
        botMsgEl.textContent = "Session expired, reconnecting...";
        if (await this.refreshSessionToken()) {
          const retryStatus = await this.sendAndStream(botMsgEl, text);
          if (retryStatus === 401) {
            botMsgEl.textContent =
              "Error 401: session could not be re-established. Please reload the page.";
          }
        } else {
          botMsgEl.textContent =
            "Error 401: session expired and could not be re-established. Please reload the page.";
        }
      }
    } catch (e) {
      botMsgEl.textContent = `Connection error: ${e}`;
    }
  }

  private async sendAndStream(botMsgEl: HTMLElement, text: string): Promise<number | "ok"> {
    const response = await fetch(`${this.apiUrl}/api/v1/chat/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${this.sessionToken}`,
      },
      body: JSON.stringify({ query: text }),
    });

    if (!response.ok) {
      if (response.status === 401) {
        return 401; // handled by caller (re-handshake + retry)
      }
      if (response.status === 429) {
        const retryAfter = response.headers.get("retry-after");
        const wait = retryAfter ? ` Please retry in ${retryAfter}s.` : " Please wait a moment.";
        botMsgEl.textContent = `Too many requests.${wait}`;
        return 429;
      }
      let detail = "";
      try { detail = (await response.json())?.error ?? ""; } catch { /* ignore non-JSON body */ }
      botMsgEl.textContent = `Error ${response.status}: ${detail || response.statusText || "request failed"}`;
      return response.status;
    }

    botMsgEl.textContent = "";
    const reader = response.body?.getReader();
    if (!reader) return "ok";

    const decoder = new TextDecoder();
    let accumulatedText = "";
    let parsedCitations: Citation[] = [];
    let traceId = "";
    let currentEvent = "message";
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      // Keep the trailing partial line for the next chunk: an SSE frame always ends with
      // "\n\n", so any leftover here is an incomplete frame, not a complete line.
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        if (line.startsWith("event: ")) {
          currentEvent = line.slice(7).trim();
        } else if (line.startsWith("data: ")) {
          try {
            const data = JSON.parse(line.slice(6));
            if (currentEvent === "token" && data.token) {
              accumulatedText += data.token;
              botMsgEl.textContent = accumulatedText;
            } else if (currentEvent === "citations" && Array.isArray(data.citations)) {
              parsedCitations = data.citations;
            } else if (currentEvent === "done") {
              traceId = data.trace_id || "";
            } else if (currentEvent === "status") {
              botMsgEl.textContent = data?.status === "searching" ? "Searching documents…" : "Thinking…";
            } else if (currentEvent === "error") {
              botMsgEl.textContent = `Error: ${data?.error || "internal error"}`;
            }
          } catch {
            // Ignore non-json SSE lines
          }
        }
      }
    }

    // Re-render finalized message with citations and feedback controls
    botMsgEl.textContent = accumulatedText || botMsgEl.textContent;
    if (traceId) {
      botMsgEl.setAttribute("data-trace-id", traceId);
    }
    if (parsedCitations.length > 0 && this.config?.capabilities.supports_citations) {
      const citEl = document.createElement("div");
      citEl.className = "rag-citations";
      citEl.textContent = "Источники: " + parsedCitations.map((c) => {
        const loc = c.page != null ? `, стр. ${c.page}` : "";
        return `[${c.citation_index}] ${c.document_title}${loc}`;
      }).join(", ");
      botMsgEl.appendChild(citEl);
    }

    if (this.config?.capabilities.supports_feedback_buttons) {
      const fbContainer = document.createElement("div");
      fbContainer.className = "rag-feedback";
      fbContainer.innerHTML = `
        <button class="rag-feedback-btn" data-action="up" title="Helpful">👍</button>
        <button class="rag-feedback-btn" data-action="down" title="Not helpful">👎</button>
      `;
      fbContainer.querySelectorAll<HTMLButtonElement>(".rag-feedback-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const action = btn.getAttribute("data-action");
          fbContainer.innerHTML = `<span style="font-size:11px;color:var(--rag-muted);">Feedback sent (${action === "up" ? "👍" : "👎"})</span>`;
        });
      });
      botMsgEl.appendChild(fbContainer);
    }
    this.messagesContainer.scrollTop = this.messagesContainer.scrollHeight;
    return "ok";
  }
}

if (!customElements.get("rag-widget")) {
  customElements.define("rag-widget", RagWidgetElement);
}

// Auto-mount if script is loaded on page
function autoBootstrap(): void {
  const existing = document.querySelector("rag-widget");
  if (!existing) {
    const widget = document.createElement("rag-widget");
    document.body.appendChild(widget);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", autoBootstrap);
} else {
  autoBootstrap();
}

export { RagWidgetElement };
