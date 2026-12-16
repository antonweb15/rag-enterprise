// Admin SPA — Single build for saas_cloud & on_premise_box (core/admin_panel.md).
//
// Features:
// - Runtime configuration via GET /api/v1/admin/config
// - Session cookie auth + CSRF token + TOTP 2FA modal
// - File Manager with drag & drop, client-side SHA256, deduplication, live status
// - Ingestion tracker (Live SSE stream over LISTEN/NOTIFY with fallback)
// - RAG Structure Viewer (parent/child chunks, tokens, norms, embeddings)
// - Access Management (Re-classification, Users, Groups, Collections, ACL)
// - License Screen (activation, plan, limits, hardware_id, restricted mode)
// - Audit Log viewer (actors, mutations, IP, payload)
// - Retrieval Playground (query diagnostics, dense/sparse/RRF/rerank scores)

import { icon, injectIconStyles } from "./icons";

// Site theme: "auto" follows the device (prefers-color-scheme); "light"/"dark" force it.
// Stored in cookie confessa_theme on the parent domain so the apex landing (confessa.by) honours it.
type ThemePreference = "auto" | "light" | "dark";

function themeCookieDomain(): string {
  const parts = location.hostname.split(".");
  return parts.length > 2 ? `; Domain=.${parts.slice(-2).join(".")}` : "";
}

function getThemePreference(): ThemePreference {
  const m = document.cookie.match(/(?:^|;\s*)confessa_theme=(light|dark)/);
  return m ? (m[1] as ThemePreference) : "auto";
}

function setThemePreference(value: ThemePreference): void {
  const secure = location.protocol === "https:" ? "; Secure" : "";
  const base = `; Path=/${themeCookieDomain()}; SameSite=Lax${secure}`;
  document.cookie = value === "auto"
    ? `confessa_theme=; Max-Age=0${base}`
    : `confessa_theme=${value}; Max-Age=31536000${base}`;
}

// Confessa final Aura palette (docs/brand/BRAND.md); inline styles reference these variables.
const BRAND_CSS = `
:root{--c-bg:#F5F4F0;--c-surf:#FFFFFF;--c-field:#F5F4F0;--c-line:#E5E3DD;--c-ink:#0F0F12;
--c-ink-2:#3A3A40;--c-muted:#6B6A66;--c-accent:#2F2FE0;--c-accent-ink:#2F2FE0;--c-on-accent:#FFFFFF;
--c-aura:#B9B5FF;--c-aura-ink:#6B4DE0;--c-spark:#D4FF3A;--c-danger:#C2362F;--c-ok:#1F8A5B;
--c-font:"Geist","Satoshi",system-ui;color-scheme:light}
:root[data-theme="dark"]{--c-bg:#0F0F12;--c-surf:#18181D;--c-field:#0F0F12;--c-line:#2C2C35;
--c-ink:#F5F4F0;--c-ink-2:#D4D4D8;--c-muted:#A1A1AA;--c-accent:#6B6BFF;--c-accent-ink:#9A9AFF;
--c-on-accent:#FFFFFF;--c-aura:#2F2FE0;--c-aura-ink:#B9B5FF;--c-danger:#FF7A70;--c-ok:#5FD39A;color-scheme:dark}
body{margin:0;background:var(--c-bg);color:var(--c-ink);-webkit-font-smoothing:antialiased}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--c-accent)!important;
box-shadow:0 0 0 3px color-mix(in srgb,var(--c-accent) 25%,transparent)}
input::placeholder,textarea::placeholder{color:var(--c-muted)}
`;

function applyTheme(): void {
  const pref = getThemePreference();
  const dark = pref === "dark" || (pref === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}

function installBrandStyles(): void {
  const style = document.createElement("style");
  style.textContent = BRAND_CSS;
  document.head.appendChild(style);
  injectIconStyles();
  applyTheme();
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
}

installBrandStyles();

interface AdminConfig {
  deployment_mode: "saas_cloud" | "on_premise_box";
  features: string[];
  branding: {
    app_name?: string;
    logo_url?: string;
    primary_color?: string;
  };
  api_version: string;
}

interface AdminUser {
  id: string;
  email: string;
  role: "admin" | "operator" | "viewer";
  is_active: boolean;
  totp_enabled: boolean;
}

interface DocumentItem {
  id: string;
  source_uri: string;
  file_name: string;
  status: "pending" | "processing" | "indexed" | "failed";
  access_level: number;
  size_bytes?: number | null;
  parent_chunk_count: number;
  child_chunk_count: number;
  error_message?: string | null;
  progress?: DocProgress | null;
  created_at: string;
  updated_at: string;
}

interface DocProgress {
  stage?: string;
  started_at?: string;
  stage_started_at?: string;
  chunks?: number;
  steps?: { stage: string; sec: number }[];
  error?: { stage?: string | null; code?: string; text?: string; detail?: string } | null;
  stall?: string;
}

const STAGE_LABELS: [string, string][] = [
  ["uploaded", "Uploaded"],
  ["queued", "Queued"],
  ["downloading", "Download"],
  ["parsing", "Read text"],
  ["chunking", "Chunks"],
  ["embedding", "Embeddings"],
  ["saving", "Save"],
  ["indexed", "Ready"],
];

function fmtDuration(sec: number): string {
  if (!isFinite(sec) || sec < 0) return "";
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return m > 0 ? `${m} min ${s} s` : `${s} s`;
}

function renderProgress(d: DocumentItem): string {
  const p = d.progress || {};
  let current = p.stage || (d.status === "indexed" ? "indexed" : "queued");
  if (d.status === "indexed") current = "indexed";
  const failedAt = d.status === "failed" ? p.error?.stage || current : null;
  const idx = STAGE_LABELS.findIndex(([k]) => k === (failedAt || current));
  const steps = STAGE_LABELS.map(([key, label], i) => {
    let icon = "○";
    let color = "var(--c-muted)";
    if (i < idx || (d.status === "indexed" && i <= idx)) {
      icon = "✓";
      color = "var(--c-ink)";
    } else if (i === idx) {
      if (d.status === "failed") {
        icon = "✕";
        color = "var(--c-danger)";
      } else {
        icon = "⏳";
        color = "var(--c-accent-ink)";
      }
    }
    const extra = key === "embedding" && i === idx && p.chunks ? ` (${p.chunks})` : "";
    return `<span style="color:${color};white-space:nowrap;">${icon} ${label}${extra}</span>`;
  }).join(' <span style="color:var(--c-muted);">→</span> ');
  const lines: string[] = [`<div style="font-size:12px;line-height:1.6;">${steps}</div>`];
  const now = Date.now();
  if (d.status === "pending" || d.status === "processing") {
    const since = p.stage_started_at ? (now - Date.parse(p.stage_started_at)) / 1000 : NaN;
    const total = p.started_at ? (now - Date.parse(p.started_at)) / 1000 : NaN;
    lines.push(`<div style="font-size:12px;color:var(--c-muted);">step ${fmtDuration(since)} · total ${fmtDuration(total)}</div>`);
  }
  if (d.status === "indexed") {
    const sum = (p.steps || []).reduce((a: number, s: { sec?: number }) => a + (s.sec || 0), 0);
    lines.push(`<div style="font-size:12px;color:var(--c-muted);">${d.child_chunk_count} chunks${sum ? ` · processed in ${fmtDuration(sum)}` : ""}</div>`);
  }
  if (p.stall && d.status !== "failed") {
    lines.push(`<div style="font-size:12px;color:var(--c-danger);">⚠ ${escapeHtml(p.stall)}</div>`);
  }
  if (d.status === "failed") {
    const text = p.error?.text || d.error_message || "Processing failed";
    const detail = p.error?.detail || d.error_message || "";
    lines.push(`<div style="font-size:12px;color:var(--c-danger);margin-top:2px;">${escapeHtml(text)}</div>`);
    if (detail && detail !== text) {
      lines.push(`<details open style="font-size:11px;color:var(--c-muted);margin-top:4px;"><summary style="cursor:pointer;color:var(--c-ink-2);">Details (technical error)</summary><code style="white-space:pre-wrap;word-break:break-all;">${escapeHtml(detail)}</code></details>`);
    }
  }
  return lines.join("");
}

interface ChunkView {
  // Matches packages/rag_core/contracts/models.py::ChunkView (the admin API contract).
  id: string;
  chunk_type: "parent" | "child";
  parent_id?: string | null;
  content: string;
  token_count: number;
  chunk_index: number;
  access_level: number;
  embedding?: number[] | null;
  sparse_vector?: Record<number, number> | null;
  embedding_model_id?: string | null;
  embedding_version?: number | null;
  children: ChunkView[];
}

interface LicenseStatus {
  is_valid: boolean;
  plan: string;
  mode: string;
  issued_at?: string | null;
  expires_at?: string | null;
  max_documents: number;
  max_users: number;
  used_documents: number;
  used_users: number;
  hardware_id?: string | null;
  restricted_mode: boolean;
  restricted_reason?: string | null;
}

interface DashboardStats {
  documents_total: number;
  documents_by_status: Record<string, number>;
  child_chunks_total: number;
  storage_bytes_used: number;
  queries_last_24h: number;
  p95_retrieval_latency_ms?: number | null;
}

interface QueueItem {
  document_id: string;
  file_name: string;
  status: string;
  stage?: string | null;
  retry_count: number;
  error_message?: string | null;
  updated_at: string;
}

interface MachineFingerprint {
  hardware_id: string;
  hostname: string;
  collected_at: string;
}

interface AuditLogItem {
  id: string;
  actor_email: string;
  action: string;
  object_type?: string | null;
  object_id?: string | null;
  ip_address?: string | null;
  payload: Record<string, unknown>;
  created_at: string;
}

interface EndUser {
  id: string;
  channel_user_id: string;
  channel: string;
  access_level: number;
  is_active: boolean;
  created_at: string;
}

interface GroupItem {
  id: string;
  name: string;
  access_level: number;
  external_ref?: string | null;
}

interface CollectionItem {
  id: string;
  name: string;
  access_level: number;
  parent_id?: string | null;
}

interface RetrievalCandidate {
  child_id: string;
  parent_id: string;
  document_id: string;
  content: string;
  dense_score?: number | null;
  sparse_score?: number | null;
  dense_rank?: number | null;
  sparse_rank?: number | null;
  rrf_score: number;
  rerank_score?: number | null;
}

interface WidgetSettings {
  widget_snippet_enabled: boolean;
  widget_page_mode: "disabled" | "public" | "private";
  widget_allowed_emails: string[];
  widget_allowed_domains: string[];
  // Read-only fields returned by GET (ignored by PUT): tenant slug, the public chat page URL
  // and a ready-to-paste embed snippet for the "Snippet" sub-section.
  slug?: string | null;
  page_url?: string;
  snippet_code?: string;
}

type TabName = "dashboard" | "files" | "chunks" | "access" | "license" | "audit" | "playground" | "widget";

// Effective limits come from GET /api/v1/admin/upload-policy (tenant limit set by the
// platform superadmin, capped by UPLOAD_HARD_MAX_MB). UPLOAD_EXTENSIONS is only a fallback.
interface UploadPolicy {
  max_bytes: number;
  limit_mb: number;
  limit_source: "tenant" | "tenant_default" | "platform";
  platform_limit_mb: number;
  max_files: number;
  allowed_extensions: string[];
  limit_description: string;
  // Total storage quota of the tenant (set by the platform superadmin).
  storage_quota_bytes?: number;
  storage_used_bytes?: number;
  storage_used_percent?: number;
  storage_quota_gb?: number;
  storage_description?: string;
}
const UPLOAD_EXTENSIONS = [".pdf", ".docx", ".doc", ".txt", ".md", ".html", ".htm", ".xlsx", ".csv", ".pptx", ".rtf", ".json"];

class AdminSPA {
  private root: HTMLElement;
  private config: AdminConfig | null = null;
  private currentUser: AdminUser | null = null;
  private csrfToken: string = "";
  private currentTab: TabName = "dashboard";
  private documents: DocumentItem[] = [];
  private uploading = false;
  // Upload state lives outside the DOM so it survives tab switches (render() recreates markup).
  private uploadStatus = { html: "", color: "var(--c-muted)" };
  private uploadPolicy: UploadPolicy | null = null;
  private docPollTimer = 0;
  private queue: QueueItem[] = [];
  private fingerprint: MachineFingerprint | null = null;
  private loadErrors: Record<string, string> = {};
  private stats: DashboardStats | null = null;
  private license: LicenseStatus | null = null;
  private auditLogs: AuditLogItem[] = [];
  private users: EndUser[] = [];
  private groups: GroupItem[] = [];
  private collections: CollectionItem[] = [];
  private sseSource: EventSource | null = null;
  // True when the current session is MFA-limited: the admin must still enrol 2FA before the
  // panel unlocks protected endpoints. Drives the dedicated enrolment screen.
  private mfaRequired: boolean = false;

  constructor(root: HTMLElement) {
    this.root = root;
  }

  async init(): Promise<void> {
    await this.fetchConfig();
    await this.checkAuth();
    this.render();
  }

  private async fetchConfig(): Promise<void> {
    try {
      const res = await fetch("/api/v1/admin/config");
      if (res.ok) {
        this.config = await res.json();
      }
    } catch (e) {
      console.warn("Failed to load /config:", e);
    }
  }

  private async checkAuth(): Promise<void> {
    try {
      const res = await fetch("/api/v1/admin/auth/me");
      if (res.ok) {
        const data = await res.json();
        this.currentUser = data.user;
        this.csrfToken = data.csrf_token || "";
        this.mfaRequired = data.mfa_required === true;
        if (!this.mfaRequired) {
          this.initSSE();
        }
        this.startSessionKeepalive();
      } else {
        this.currentUser = null;
      }
    } catch {
      this.currentUser = null;
    }
  }

  private keepaliveTimer = 0;

  private startSessionKeepalive(): void {
    if (this.keepaliveTimer) return;
    const ping = async () => {
      if (document.visibilityState !== "visible" || !this.currentUser) return;
      try {
        const res = await fetch("/api/v1/admin/auth/me");
        if (res.ok) {
          const data = await res.json();
          this.csrfToken = data.csrf_token || this.csrfToken;
        } else if (res.status === 401) {
          window.clearInterval(this.keepaliveTimer);
          this.keepaliveTimer = 0;
          this.currentUser = null;
          this.render();
        }
      } catch {}
    };
    this.keepaliveTimer = window.setInterval(ping, 10 * 60 * 1000);
    document.addEventListener("visibilitychange", ping);
  }

  private initSSE(): void {
    if (this.sseSource) {
      this.sseSource.close();
    }
    try {
      this.sseSource = new EventSource("/api/v1/admin/events/ingest");
      this.sseSource.addEventListener("document_status", (e: MessageEvent) => {
        try {
          const updated = JSON.parse(e.data);
          const idx = this.documents.findIndex((d) => d.id === updated.document_id);
          if (idx >= 0 && this.documents[idx].status !== updated.status) {
            this.documents[idx].status = updated.status;
            // Update the visible row in place instead of re-rendering the whole app (and
            // re-fetching the document list) on every ingest event. The 3s poll refreshes
            // the full progress while a document is pending/processing.
            const row = document
              .querySelector(`.reindex-btn[data-id="${updated.document_id}"]`)
              ?.closest("tr");
            const cell = row?.querySelector("td.doc-progress") as HTMLElement | null;
            if (cell) cell.innerHTML = renderProgress(this.documents[idx]);
          }
        } catch {}
      });
    } catch (e) {
      console.warn("SSE connection failed, falling back to polling", e);
    }
  }

  private async apiRequest(path: string, options: RequestInit = {}): Promise<Response> {
    const headers = new Headers(options.headers || {});
    if (this.csrfToken && ["POST", "PUT", "PATCH", "DELETE"].includes((options.method || "GET").toUpperCase())) {
      headers.set("X-CSRF-Token", this.csrfToken);
    }
    return fetch(path, { ...options, headers });
  }

  render(): void {
    if (!this.currentUser) {
      this.renderLogin();
      return;
    }
    if (this.mfaRequired) {
      this.renderTwoFactorSetup();
      return;
    }
    this.renderApp();
  }

  private renderLogin(): void {
    // Pre-fill only the last used email (never the password) so the browser password manager can
    // still offer saved credentials; the field stays empty on first use.
    const lastEmail = localStorage.getItem("last_admin_email") || "";
    this.root.innerHTML = `
      <div style="min-height: 100vh; display: flex; align-items: center; justify-content: center; background: var(--c-field); font-family: var(--c-font), -apple-system, sans-serif; color: var(--c-ink);">
        <div style="background: var(--c-surf); padding: 32px; border-radius: 28px; width: 100%; max-width: 400px; box-shadow: 0 30px 80px -30px rgba(47,47,224,.35); border: 1px solid var(--c-line);">
          <h2 style="margin: 0 0 8px 0; font-size: 26px; font-weight: 600; text-align: center; letter-spacing: -0.6px;"><span style="display:block;width:44px;height:44px;margin:0 auto 18px;border-radius:46% 54% 50% 50% / 52% 46% 54% 48%;background:linear-gradient(140deg,var(--c-aura),var(--c-accent));"></span>confessa admin</h2>
          <p style="margin: 0 0 24px 0; color: var(--c-muted); font-size: 14px; text-align: center;">Private Operator Contour</p>
          <form id="login-form">
            <div style="margin-bottom: 16px;">
              <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Email</label>
              <input type="email" id="login-email" name="email" autocomplete="username" required placeholder="admin@example.com" value="${escapeHtml(lastEmail)}" style="width: 100%; box-sizing: border-box; padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;" />
            </div>
            <div style="margin-bottom: 16px;">
              <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Password</label>
              <input type="password" id="login-password" name="password" autocomplete="current-password" required style="width: 100%; box-sizing: border-box; padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;" />
            </div>
            <div style="margin-bottom: 24px;">
              <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">2FA Code (if enabled)</label>
              <input type="text" id="login-totp" name="one-time-code" autocomplete="one-time-code" inputmode="numeric" maxlength="6" placeholder="6-digit code from your authenticator app" style="width: 100%; box-sizing: border-box; padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;" />
              <div style="color: var(--c-muted); font-size: 12px; margin-top: 6px;">Leave empty if you have not enabled two-factor authentication yet.</div>
            </div>
            <button type="submit" style="width: 100%; padding: 12px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; font-weight: 600; cursor: pointer; font-size: 14px;">Sign In</button>
            <div id="login-error" style="color: var(--c-danger); font-size: 13px; margin-top: 12px; text-align: center;"></div>
          </form>
        </div>
      </div>
    `;

    const form = document.getElementById("login-form") as HTMLFormElement;
    form.onsubmit = async (e) => {
      e.preventDefault();
      const email = (document.getElementById("login-email") as HTMLInputElement).value;
      const password = (document.getElementById("login-password") as HTMLInputElement).value;
      const totp = (document.getElementById("login-totp") as HTMLInputElement).value;
      const errBox = document.getElementById("login-error")!;
      errBox.textContent = "";

      try {
        const res = await fetch("/api/v1/admin/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: jsonSafe({ email, password, totp_code: totp || undefined }),
        });
        if (res.ok) {
          const data = await res.json();
          this.currentUser = data.user;
          this.csrfToken = data.csrf_token || "";
          this.mfaRequired = data.mfa_required === true;
          // Remember the email for next time (password is never stored).
          try {
            localStorage.setItem("last_admin_email", email);
          } catch {}
          if (!this.mfaRequired) {
            this.initSSE();
          }
          this.render();
        } else {
          const err = await res.json();
          errBox.textContent = err.error || "Login failed";
        }
      } catch {
        errBox.textContent = "Network error during login";
      }
    };
  }

  private renderTwoFactorSetup(): void {
    this.root.innerHTML = `
      <div style="min-height: 100vh; display: flex; align-items: center; justify-content: center; background: var(--c-field); font-family: var(--c-font), -apple-system, sans-serif; color: var(--c-ink);">
        <div style="background: var(--c-surf); padding: 32px; border-radius: 28px; width: 100%; max-width: 440px; box-shadow: 0 30px 80px -30px rgba(47,47,224,.35); border: 1px solid var(--c-line);">
          <h2 style="margin: 0 0 8px 0; font-size: 22px; font-weight: 600; text-align: center;">Enable Two-Factor Authentication</h2>
          <p style="margin: 0 0 20px 0; color: var(--c-muted); font-size: 13px; text-align: center;">
            Your account requires 2FA. Scan the key with an authenticator app (Google Authenticator, 1Password, Authy), then enter the 6-digit code to finish.
          </p>
          <div id="2fa-body" style="color: var(--c-muted); text-align: center;">Loading…</div>
          <button id="2fa-logout" style="margin-top: 20px; width: 100%; padding: 8px; background: var(--c-line); color: var(--c-ink-2); border: none; border-radius: 6px; cursor: pointer; font-size: 13px;">Back to login</button>
        </div>
      </div>
    `;

    const logoutBtn = document.getElementById("2fa-logout")!;
    logoutBtn.onclick = async () => {
      try {
        await this.apiRequest("/api/v1/admin/auth/logout", { method: "POST" });
      } catch {}
      this.currentUser = null;
      this.mfaRequired = false;
      this.render();
    };

    void this.loadTwoFactorSetup();
  }

  private async loadTwoFactorSetup(): Promise<void> {
    const body = document.getElementById("2fa-body");
    if (!body) return;

    let secret = "";
    let otpauthUri = "";
    try {
      const res = await this.apiRequest("/api/v1/admin/auth/2fa/setup", { method: "POST" });
      if (!res.ok) {
        body.innerHTML = `<div style="color: var(--c-danger); font-size: 13px;">Failed to start 2FA setup (HTTP ${res.status}).</div>`;
        return;
      }
      const data = await res.json();
      secret = data.secret || "";
      otpauthUri = data.otpauth_uri || "";
    } catch {
      body.innerHTML = `<div style="color: var(--c-danger); font-size: 13px;">Network error while starting 2FA setup.</div>`;
      return;
    }

    body.innerHTML = `
      <div style="text-align: left;">
        <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Secret key (manual entry)</label>
        <div style="padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; font-family: monospace; font-size: 14px; word-break: break-all; margin-bottom: 8px;">${escapeHtml(secret)}</div>
        <a href="${escapeHtml(otpauthUri)}" style="color: var(--c-accent-ink); font-size: 12px; word-break: break-all;">Open in authenticator app</a>
        <div style="margin: 20px 0 16px 0;">
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Enter 6-digit code</label>
          <input type="text" id="2fa-code" inputmode="numeric" maxlength="6" placeholder="123456" style="width: 100%; box-sizing: border-box; padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;" />
        </div>
        <button id="2fa-verify" style="width: 100%; padding: 12px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; font-weight: 600; cursor: pointer; font-size: 14px;">Verify & Enable</button>
        <div id="2fa-msg" style="font-size: 13px; margin-top: 12px; text-align: center;"></div>
      </div>
    `;

    const verifyBtn = document.getElementById("2fa-verify") as HTMLButtonElement;
    const codeEl = document.getElementById("2fa-code") as HTMLInputElement;
    const msg = document.getElementById("2fa-msg")!;
    verifyBtn.onclick = async () => {
      const code = codeEl.value.trim();
      if (!code) {
        msg.style.color = "var(--c-danger)";
        msg.textContent = "Please enter the code from your authenticator app.";
        return;
      }
      msg.style.color = "var(--c-muted)";
      msg.textContent = "Verifying…";
      try {
        const res = await this.apiRequest("/api/v1/admin/auth/2fa/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: jsonSafe({ code }),
        });
        if (res.ok) {
          // 2FA is now enabled, but the current session is still MFA-limited. Clear it and send the
          // user back to login to obtain a full session with the fresh TOTP code.
          try {
            await this.apiRequest("/api/v1/admin/auth/logout", { method: "POST" });
          } catch {}
          this.currentUser = null;
          this.mfaRequired = false;
          this.render();
          const errBox = document.getElementById("login-error");
          if (errBox) {
            errBox.style.color = "var(--c-ok)";
            errBox.textContent = "2FA enabled. Please sign in again with your authenticator code.";
          }
        } else {
          let errText = `Verification failed (HTTP ${res.status}).`;
          try {
            const err = await res.json();
            if (err && (err.message || err.error)) errText = err.message || err.error;
          } catch {}
          msg.style.color = "var(--c-danger)";
          msg.textContent = errText;
        }
      } catch {
        msg.style.color = "var(--c-danger)";
        msg.textContent = "Network error during verification.";
      }
    };
  }

  private renderApp(): void {
    const isBox = this.config?.deployment_mode === "on_premise_box";
    const modeBadge = isBox ? `${icon("box", 12)} On-Premise Box` : `${icon("cloud", 12)} SaaS Cloud`;

    this.root.innerHTML = `
      <div style="display: flex; min-height: 100vh; background: var(--c-field); font-family: var(--c-font), -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: var(--c-ink);">
        <!-- Sidebar -->
        <aside style="width: 250px; background: var(--c-surf); border-right: 1px solid var(--c-line); display: flex; flex-direction: column;">
          <div style="padding: 20px; border-bottom: 1px solid var(--c-line);">
            <h1 style="font-size: 20px; margin: 0; font-weight: 700; color: var(--c-accent-ink); letter-spacing: -0.6px;">confessa</h1>
            <div class="mode-badge" style="margin-top: 6px; padding: 2px 8px; font-size: 11px; border-radius: 9999px; background: var(--c-line); color: var(--c-muted);">${modeBadge}</div>
          </div>
          <nav style="flex: 1; padding: 12px;">
            ${this.renderNavItem("dashboard", "Dashboard")}
            ${this.renderNavItem("files", "File Manager")}
            ${this.renderNavItem("chunks", "RAG Structure")}
            ${this.renderNavItem("access", "Access Control")}
            ${this.renderNavItem("license", "License")}
            ${this.renderNavItem("audit", "Audit Log")}
            ${this.renderNavItem("playground", "Playground")}
            ${this.currentUser?.role === "admin" ? this.renderNavItem("widget", "Widget") : ""}
          </nav>
          <div style="padding: 16px; border-top: 1px solid var(--c-line); font-size: 13px;">
            <div style="font-weight: 600; color: var(--c-ink-2);">${this.currentUser?.email}</div>
            <div style="color: var(--c-muted); text-transform: capitalize;">Role: ${this.currentUser?.role}</div>
            <label for="theme-select" style="display: block; margin-top: 10px; color: var(--c-muted); font-size: 12px;">Site theme</label>
            <select id="theme-select" style="margin-top: 4px; width: 100%; padding: 6px 8px; background: var(--c-line); color: var(--c-ink-2); border: none; border-radius: 4px; font-size: 12px;">
              <option value="auto" ${getThemePreference() === "auto" ? "selected" : ""}>Auto (follow device)</option>
              <option value="light" ${getThemePreference() === "light" ? "selected" : ""}>Light (forced)</option>
              <option value="dark" ${getThemePreference() === "dark" ? "selected" : ""}>Dark (forced)</option>
            </select>
            <button id="logout-btn" style="margin-top: 10px; width: 100%; padding: 6px 12px; background: var(--c-line); color: var(--c-danger); border: none; border-radius: 4px; cursor: pointer; font-size: 12px;">Logout</button>
          </div>
        </aside>

        <!-- Main Content -->
        <main style="flex: 1; padding: 28px; overflow-y: auto;">
          <div id="tab-content"></div>
        </main>
      </div>
    `;

    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        const tab = (e.currentTarget as HTMLElement).getAttribute("data-tab") as TabName;
        this.switchTab(tab);
      });
    });

    const themeSelect = document.getElementById("theme-select") as HTMLSelectElement | null;
    if (themeSelect) {
      themeSelect.onchange = () => { setThemePreference(themeSelect.value as ThemePreference); applyTheme(); }
    }

    const logoutBtn = document.getElementById("logout-btn");
    if (logoutBtn) {
      logoutBtn.onclick = async () => {
        await this.apiRequest("/api/v1/admin/auth/logout", { method: "POST" });
        this.currentUser = null;
        if (this.sseSource) this.sseSource.close();
        this.render();
      };
    }

    this.renderCurrentTab();
  }

  private renderNavItem(tab: TabName, title: string): string {
    const isActive = this.currentTab === tab;
    return `
      <div class="nav-item${isActive ? " is-active" : ""}" data-tab="${tab}">
        ${icon(tab)}<span>${title}</span>
      </div>
    `;
  }

  // Switches tabs by re-rendering ONLY the content area (and toggling the active nav highlight),
  // instead of rebuilding the whole sidebar + shell on every click - the previous full
  // `this.render()` made menu navigation feel sluggish and lost scroll position.
  private switchTab(tab: TabName): void {
    if (tab === this.currentTab) {
      void this.renderCurrentTab();
      return;
    }
    this.currentTab = tab;
    document.querySelectorAll(".nav-item").forEach((el) => {
      el.classList.toggle("is-active", el.getAttribute("data-tab") === tab);
    });
    void this.renderCurrentTab();
  }

  private async renderCurrentTab(): Promise<void> {
    const container = document.getElementById("tab-content");
    if (!container) return;

    this.loadErrors = {};

    if (this.currentTab === "dashboard") {
      await this.loadStats();
      const s = this.stats;
      const byStatus = Object.entries(s?.documents_by_status || {});
      container.innerHTML = `
        ${sectionHeader("Dashboard", "Overview of the knowledge base: how many documents are uploaded and indexed, how many vector chunks exist, the ingestion queue, query volume and latency.")}
        ${errorBox(this.loadErrors.dashboard)}
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 24px;">
          ${statCard("Total Documents", s?.documents_total ?? 0, "var(--c-accent-ink)")}
          ${statCard("Child Chunks (Vectors)", s?.child_chunks_total ?? 0, "var(--c-aura-ink)")}
          ${statCard("Storage Used", fmtBytes(s?.storage_bytes_used ?? 0), "var(--c-ink-2)")}
          ${statCard("Queries (24h)", s?.queries_last_24h ?? 0, "var(--c-ok)")}
          ${statCard("P95 Retrieval Latency", s?.p95_retrieval_latency_ms != null ? `${s.p95_retrieval_latency_ms} ms` : "—", "#f59e0b")}
        </div>
        ${
          s && !s.documents_total
            ? `<div style="background: var(--c-surf); padding: 16px 20px; border-radius: 8px; border: 1px solid var(--c-line); margin-bottom: 24px; color: var(--c-muted); font-size: 14px;">
                 The knowledge base is empty. Open <strong>File Manager</strong>, click <strong>+ Upload Files</strong> (or drop files) — indexing starts automatically and progress appears here and in the file table.
               </div>`
            : ""
        }
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 20px;">
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0; font-size: 16px;">Documents by status</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <tbody>
                ${
                  byStatus.length
                    ? byStatus.map(([k, v]) => `<tr style="border-top: 1px solid var(--c-line);"><td style="padding: 6px;">${escapeHtml(k)}</td><td style="padding: 6px; text-align: right; font-weight: 600;">${v}</td></tr>`).join("")
                    : emptyRow(2, "No documents yet")
                }
              </tbody>
            </table>
          </div>
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0; font-size: 16px;">Ingestion queue</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <thead><tr style="text-align: left; color: var(--c-muted);"><th style="padding: 6px;">File</th><th style="padding: 6px;">Status</th><th style="padding: 6px;">Stage</th><th style="padding: 6px;">Retries</th></tr></thead>
              <tbody>
                ${
                  this.queue.length
                    ? this.queue
                        .map(
                          (q) => `<tr style="border-top: 1px solid var(--c-line);">
                            <td style="padding: 6px;">${escapeHtml(q.file_name)}</td>
                            <td style="padding: 6px; color: ${q.status === "failed" ? "var(--c-danger)" : "inherit"};">${escapeHtml(q.status)}${q.error_message ? `<div style="font-size: 11px; color: var(--c-danger);">${escapeHtml(q.error_message)}</div>` : ""}</td>
                            <td style="padding: 6px;">${escapeHtml(q.stage || "—")}</td>
                            <td style="padding: 6px;">${q.retry_count}</td>
                          </tr>`
                        )
                        .join("")
                    : emptyRow(4, "Queue is empty — nothing is being indexed right now")
                }
              </tbody>
            </table>
          </div>
        </div>
      `;
    } else if (this.currentTab === "files") {
      await this.loadDocuments();
      container.innerHTML = `
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px;">
          <h2 style="margin: 0; font-size: 22px;">Document Manager & Ingestion</h2>
          <div style="display: flex; gap: 10px;">
            <select id="upload-access-level" title="Access level for new files" style="padding: 8px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink);">
              <option value="0">Public</option>
              <option value="1">Internal</option>
              <option value="2">Confidential</option>
              <option value="3">Strict</option>
            </select>
            <input type="file" id="file-upload-input" multiple accept="${UPLOAD_EXTENSIONS.join(",")}" style="display: none;" />
            <button id="upload-btn" style="padding: 8px 16px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; cursor: pointer; font-weight: 600;">+ Upload Files</button>
          </div>
        </div>

        <p style="margin: -8px 0 20px 0; color: var(--c-muted); font-size: 14px; max-width: 820px;">Upload documents into the knowledge base. Pick an access level, then click <strong>+ Upload Files</strong> or drop files below — upload and indexing start immediately; progress is shown per file. Use Reindex / Reclassify / Delete per row.</p>
        ${errorBox(this.loadErrors.files)}
        <div id="drop-zone" style="border: 2px dashed var(--c-line); border-radius: 8px; padding: 24px; text-align: center; color: var(--c-muted); margin-bottom: 24px; background: var(--c-surf);">
          Drag and drop files here (${(this.uploadPolicy?.allowed_extensions || UPLOAD_EXTENSIONS).join(", ")}${this.uploadPolicy ? `; up to ${this.uploadPolicy.limit_mb} MB each` : ""})
          ${this.uploadPolicy ? `<div style="font-size: 12px; margin-top: 6px;">${escapeHtml(this.uploadPolicy.limit_description)}</div>` : ""}
        </div>
        ${this.renderStorageBar()}
        <div id="upload-status" style="margin: -12px 0 20px 0; font-size: 14px;"></div>

        <table style="width: 100%; border-collapse: collapse; background: var(--c-surf); border-radius: 8px; overflow: hidden; border: 1px solid var(--c-line);">
          <thead>
            <tr style="background: var(--c-field); text-align: left; font-size: 13px; color: var(--c-muted);">
              <th style="padding: 12px 16px;">File Name</th>
              <th style="padding: 12px 16px;">Status</th>
              <th style="padding: 12px 16px;">Access Level</th>
              <th style="padding: 12px 16px;">Chunks (P/C)</th>
              <th style="padding: 12px 16px;">Uploaded</th>
              <th style="padding: 12px 16px; text-align: right;">Actions</th>
            </tr>
          </thead>
          <tbody>
            ${this.documents
              .map(
                (d) => `
              <tr style="border-top: 1px solid var(--c-line); font-size: 14px;">
                <td style="padding: 12px 16px; font-weight: 500;">${escapeHtml(d.file_name)}</td>
                <td class="doc-progress" style="padding: 12px 16px; min-width: 340px;">${renderProgress(d)}</td>
                <td style="padding: 12px 16px;">Level ${d.access_level}</td>
                <td style="padding: 12px 16px;">${d.parent_chunk_count} / ${d.child_chunk_count}</td>
                <td style="padding: 12px 16px; color: var(--c-muted); font-size: 13px;">${new Date(d.created_at).toLocaleString()}</td>
                <td style="padding: 12px 16px; text-align: right;">
                  <button class="reclass-btn" data-id="${d.id}" data-level="${d.access_level}" style="padding: 4px 8px; background: var(--c-line); color: var(--c-accent-ink); border: none; border-radius: 4px; cursor: pointer; margin-right: 4px;">Reclassify</button>
                  <button class="reindex-btn" data-id="${d.id}" style="padding: 4px 8px; background: ${d.status === "failed" || d.progress?.stall ? "var(--c-accent)" : "var(--c-line)"}; color: ${d.status === "failed" || d.progress?.stall ? "var(--c-on-accent)" : "var(--c-aura-ink)"}; border: none; border-radius: 4px; cursor: pointer; margin-right: 4px;">${d.status === "failed" || d.progress?.stall ? "Retry" : "Reindex"}</button>
                  <button class="delete-btn" data-id="${d.id}" style="padding: 4px 8px; background: var(--c-line); color: var(--c-danger); border: none; border-radius: 4px; cursor: pointer;">Delete</button>
                </td>
              </tr>
            `
              )
              .join("") || emptyRow(6, "No documents yet — click “+ Upload Files” or drop files above.")}
          </tbody>
        </table>
      `;

      this.wireFileManagerEvents();
      this.paintUpload();
    } else if (this.currentTab === "chunks") {
      await this.loadDocuments();
      container.innerHTML = `
        ${sectionHeader("RAG Structure & Chunk Viewer", "Read-only inspection of how a document was split for retrieval: parent chunks (context) and child chunks (vectors). Choose a document — its chunks load immediately, no extra button needed. Uploading is done in File Manager.")}
        ${errorBox(this.loadErrors.files)}
        ${this.documents.length ? "" : `<div style="background: var(--c-surf); padding: 16px 20px; border-radius: 8px; border: 1px solid var(--c-line); margin-bottom: 20px; color: var(--c-muted); font-size: 14px;">No documents yet. Upload files in <strong>File Manager</strong>; once indexed they appear here.</div>`}
        <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line); margin-bottom: 20px;">
          <label style="display: block; font-size: 14px; margin-bottom: 8px;">Select Document:</label>
          <select id="chunk-doc-select" style="padding: 8px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); width: 100%; max-width: 400px;">
            <option value="">-- Choose document --</option>
            ${this.documents.map((d) => `<option value="${d.id}">${escapeHtml(d.file_name)} (${d.status})</option>`).join("")}
          </select>
        </div>
        <div id="chunks-tree"></div>
      `;

      const select = document.getElementById("chunk-doc-select") as HTMLSelectElement;
      select.onchange = async () => {
        const tree = document.getElementById("chunks-tree")!;
        if (!select.value) {
          tree.innerHTML = "";
          return;
        }
        tree.innerHTML = `<div style="color: var(--c-muted); font-size: 14px;">Loading chunks…</div>`;
        const res = await this.apiRequest(`/api/v1/admin/documents/${select.value}/chunks`);
        if (!res.ok) {
          tree.innerHTML = errorBox(await describeError(res));
          return;
        }
        {
          const parents: ChunkView[] = await res.json();
          if (!parents.length) {
            tree.innerHTML = `<div style="background: var(--c-surf); padding: 16px 20px; border-radius: 8px; border: 1px solid var(--c-line); color: var(--c-muted); font-size: 14px;">This document has no chunks yet — it is still being indexed or indexing failed. Check its status in File Manager and use Reindex/Retry.</div>`;
            return;
          }
          const renderChunk = (c: ChunkView): string => {
            const norm = c.embedding?.length
              ? Math.sqrt(c.embedding.reduce((a, v) => a + v * v, 0))
              : NaN;
            const normText = isFinite(norm) ? ` | Norm: ${norm.toFixed(3)}` : "";
            return `
              <div style="border-left: 3px solid ${c.chunk_type === "parent" ? "var(--c-accent-ink)" : "var(--c-aura-ink)"}; padding-left: 12px; margin-bottom: 12px;">
                <div style="font-size: 12px; color: var(--c-muted);">${c.chunk_type.toUpperCase()} CHUNK #${c.chunk_index} | ${c.token_count} tokens${normText}</div>
                <div style="margin-top: 4px; font-size: 14px; color: var(--c-ink-2); white-space: pre-wrap;">${escapeHtml(c.content)}</div>
              </div>
            `;
          };
          const total = parents.reduce((n, p) => n + 1 + (p.children?.length || 0), 0);
          tree.innerHTML = `
            <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
              <h3 style="margin-top: 0; font-size: 16px;">Found ${total} chunks</h3>
              ${parents.map((p) => renderChunk(p) + (p.children || []).map(renderChunk).join("")).join("")}
            </div>
          `;
        }
      };
    } else if (this.currentTab === "access") {
      await this.loadAccessData();
      container.innerHTML = `
        ${sectionHeader("Access Control", "Who may see which documents in RAG answers. Every document has an access level (0 Public … 3 Strict); end users (widget/Telegram/etc.) get a clearance level directly or via groups; collections group documents. The assistant answers a user only from documents at or below their clearance. Requires the Admin role.")}
        ${errorBox(this.loadErrors.access)}
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 20px;">
          <!-- Users -->
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0;">End Users & Clearance</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <thead>
                <tr style="text-align: left; color: var(--c-muted);">
                  <th style="padding: 6px;">User ID</th>
                  <th style="padding: 6px;">Channel</th>
                  <th style="padding: 6px;">Level</th>
                </tr>
              </thead>
              <tbody>
                ${this.users
                  .map(
                    (u) => `
                  <tr style="border-top: 1px solid var(--c-line);">
                    <td style="padding: 6px;">${u.channel_user_id}</td>
                    <td style="padding: 6px;">${u.channel}</td>
                    <td style="padding: 6px;">Level ${u.access_level}</td>
                  </tr>
                `
                  )
                  .join("") || emptyRow(3, "No end users yet — they appear after their first message via a channel.")}
              </tbody>
            </table>
          </div>

          <!-- Groups -->
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0;">Groups (Enterprise ACL)</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <thead>
                <tr style="text-align: left; color: var(--c-muted);">
                  <th style="padding: 6px;">Group Name</th>
                  <th style="padding: 6px;">Base Level</th>
                </tr>
              </thead>
              <tbody>
                ${this.groups
                  .map(
                    (g) => `
                  <tr style="border-top: 1px solid var(--c-line);">
                    <td style="padding: 6px;">${g.name}</td>
                    <td style="padding: 6px;">Level ${g.access_level}</td>
                  </tr>
                `
                  )
                  .join("") || emptyRow(2, "No groups yet.")}
              </tbody>
            </table>
          </div>

          <!-- Collections -->
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0;">Document Collections</h3>
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
              <thead>
                <tr style="text-align: left; color: var(--c-muted);">
                  <th style="padding: 6px;">Collection Name</th>
                  <th style="padding: 6px;">Access Level</th>
                </tr>
              </thead>
              <tbody>
                ${this.collections
                  .map(
                    (c) => `
                  <tr style="border-top: 1px solid var(--c-line);">
                    <td style="padding: 6px;">${c.name}</td>
                    <td style="padding: 6px;">Level ${c.access_level}</td>
                  </tr>
                `
                  )
                  .join("") || emptyRow(2, "No collections yet.")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    } else if (this.currentTab === "license") {
      await this.loadLicense();
      container.innerHTML = `
        ${sectionHeader("License", "Current plan, validity and limits (documents / users). For an on-premise install, send the machine fingerprint below to the vendor and paste the received activation key into the form.")}
        ${errorBox(this.loadErrors.license)}
        ${
          this.license?.restricted_mode
            ? `<div style="background: #7f1d1d; border: 1px solid var(--c-danger); padding: 16px; border-radius: 8px; margin-bottom: 20px; color: #fecaca;">
                 <strong>⚠️ RESTRICTED MODE:</strong> ${this.license.restricted_reason || "License is expired or invalid"}
               </div>`
            : ""
        }
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 20px;">
          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0;">Current License</h3>
            ${
              this.license
                ? `<p><strong>Plan:</strong> ${escapeHtml(String(this.license.plan ?? "—"))}</p>
            <p><strong>Mode:</strong> ${escapeHtml(String(this.license.mode ?? "—"))}</p>
            <p><strong>Valid:</strong> ${this.license.is_valid ? "✅ Yes" : "❌ No — license not activated or expired"}</p>
            <p><strong>Expires:</strong> ${this.license.expires_at ? new Date(this.license.expires_at).toLocaleString() : "—"}</p>
            <p><strong>Documents:</strong> ${this.license.used_documents ?? 0} / ${this.license.max_documents || "∞"}</p>
            <p><strong>Users:</strong> ${this.license.used_users ?? 0} / ${this.license.max_users || "∞"}</p>`
                : `<p style="color: var(--c-muted);">License status is unavailable.</p>`
            }
            <p><strong>Machine fingerprint:</strong> <code style="background: var(--c-field); padding: 2px 6px; border-radius: 4px; word-break: break-all;">${escapeHtml(this.fingerprint?.hardware_id || this.license?.hardware_id || "cloud-managed")}</code></p>
            ${this.fingerprint ? `<p style="color: var(--c-muted); font-size: 13px;">Host: ${escapeHtml(this.fingerprint.hostname)}</p>` : ""}
          </div>

          <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
            <h3 style="margin-top: 0;">Activate New License</h3>
            <form id="activate-license-form">
              <label style="display: block; font-size: 13px; margin-bottom: 6px;">Activation Code / Token / .key</label>
              <textarea id="license-key-input" placeholder="RAG-ENT-XXXX-YYYY or paste PASETO token" style="width: 100%; box-sizing: border-box; height: 100px; padding: 10px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-family: monospace; font-size: 13px; margin-bottom: 12px;"></textarea>
              <button type="submit" style="padding: 10px 20px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; font-weight: 600; cursor: pointer;">Activate</button>
            </form>
          </div>
        </div>
      `;

      const form = document.getElementById("activate-license-form") as HTMLFormElement;
      form.onsubmit = async (e) => {
        e.preventDefault();
        const code = (document.getElementById("license-key-input") as HTMLTextAreaElement).value;
        const res = await this.apiRequest("/api/v1/admin/license/activate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: jsonSafe({ activation_code: code }),
        });
        if (res.ok) {
          alert("License activated!");
          this.render();
        } else {
          alert(await describeError(res));
        }
      };
    } else if (this.currentTab === "audit") {
      await this.loadAudit();
      container.innerHTML = `
        ${sectionHeader("Audit Log", "Security journal of every change: logins, uploads, deletions, reclassification, ACL and license changes — who, when, from which IP. Requires the Admin role.")}
        ${errorBox(this.loadErrors.audit)}
        <table style="width: 100%; border-collapse: collapse; background: var(--c-surf); border-radius: 8px; overflow: hidden; border: 1px solid var(--c-line); font-size: 13px;">
          <thead>
            <tr style="background: var(--c-field); text-align: left; color: var(--c-muted);">
              <th style="padding: 10px 14px;">Timestamp</th>
              <th style="padding: 10px 14px;">Actor</th>
              <th style="padding: 10px 14px;">Action</th>
              <th style="padding: 10px 14px;">Object</th>
              <th style="padding: 10px 14px;">IP Address</th>
            </tr>
          </thead>
          <tbody>
            ${this.auditLogs
              .map(
                (a) => `
              <tr style="border-top: 1px solid var(--c-line);">
                <td style="padding: 10px 14px; color: var(--c-muted);">${new Date(a.created_at).toLocaleString()}</td>
                <td style="padding: 10px 14px; font-weight: 500;">${escapeHtml(a.actor_email || "system")}</td>
                <td style="padding: 10px 14px;"><code style="background: var(--c-field); padding: 2px 6px; border-radius: 4px; color: var(--c-accent-ink);">${escapeHtml(a.action)}</code></td>
                <td style="padding: 10px 14px;">${a.object_type || "—"}</td>
                <td style="padding: 10px 14px; color: var(--c-muted);">${a.ip_address || "local"}</td>
              </tr>
            `
              )
              .join("") || emptyRow(5, "No events yet — actions such as uploads, deletions or license activation will be recorded here.")}
          </tbody>
        </table>
      `;
    } else if (this.currentTab === "playground") {
      container.innerHTML = `
        <h2 style="margin: 0 0 20px 0; font-size: 22px;">Retrieval Diagnostics Playground</h2>
        <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line); margin-bottom: 24px;">
          <div style="display: flex; gap: 12px; margin-bottom: 12px;">
            <input type="text" id="play-query" placeholder="Enter test query..." style="flex: 1; padding: 10px 14px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;" />
            <select id="play-level" style="padding: 10px 14px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink);">
              <option value="0">Level 0 (Public)</option>
              <option value="1">Level 1 (Internal)</option>
              <option value="2">Level 2 (Confidential)</option>
              <option value="3">Level 3 (Strict)</option>
            </select>
            <button id="play-btn" style="padding: 10px 20px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; font-weight: 600; cursor: pointer;">Search</button>
          </div>
        </div>
        <div id="play-results"></div>
      `;

      const playBtn = document.getElementById("play-btn")!;
      playBtn.onclick = async () => {
        const query = (document.getElementById("play-query") as HTMLInputElement).value;
        const level = parseInt((document.getElementById("play-level") as HTMLSelectElement).value, 10);
        if (!query.trim()) return;

        const res = await this.apiRequest("/api/v1/admin/playground/retrieve", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: jsonSafe({ query, access_level: level }),
        });
        if (res.ok) {
          const data = await res.json();
          const candidates: RetrievalCandidate[] = data.candidates || [];
          const box = document.getElementById("play-results")!;
          box.innerHTML = `
            <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
              <h3 style="margin-top: 0;">Candidates (${candidates.length})</h3>
              ${candidates
                .map(
                  (c, idx) => `
                <div style="padding: 12px; border-bottom: 1px solid var(--c-line);">
                  <div style="display: flex; justify-content: space-between; font-size: 13px; color: var(--c-muted); margin-bottom: 4px;">
                    <span>#${idx + 1} | RRF Score: ${c.rrf_score.toFixed(4)} | Rerank: ${c.rerank_score ? c.rerank_score.toFixed(4) : "—"}</span>
                    <span>Dense: ${c.dense_rank || "—"} | Sparse: ${c.sparse_rank || "—"}</span>
                  </div>
                  <div style="font-size: 14px; color: var(--c-ink-2);">${escapeHtml(c.content)}</div>
                </div>
              `
                )
                .join("")}
            </div>
          `;
        }
      };
    } else if (this.currentTab === "widget") {
      await this.renderWidgetTab(container);
    }
  }

  private async renderWidgetTab(container: HTMLElement): Promise<void> {
    container.innerHTML = `
      <h2 style="margin: 0 0 20px 0; font-size: 22px;">Widget Settings</h2>
      <div style="color: var(--c-muted);">Loading…</div>
    `;

    const res = await this.apiRequest("/api/v1/admin/widget-settings");
    if (res.status === 403) {
      container.innerHTML = `
        <h2 style="margin: 0 0 20px 0; font-size: 22px;">Widget Settings</h2>
        <div style="background: #7f1d1d; border: 1px solid var(--c-danger); padding: 16px; border-radius: 8px; color: #fecaca;">
          Insufficient permissions to access widget settings.
        </div>
      `;
      return;
    }
    if (!res.ok) {
      container.innerHTML = `
        <h2 style="margin: 0 0 20px 0; font-size: 22px;">Widget Settings</h2>
        <div style="background: #7f1d1d; border: 1px solid var(--c-danger); padding: 16px; border-radius: 8px; color: #fecaca;">
          Failed to load widget settings (HTTP ${res.status}).
        </div>
      `;
      return;
    }

    let settings: WidgetSettings;
    try {
      settings = await res.json();
    } catch {
      settings = {
        widget_snippet_enabled: false,
        widget_page_mode: "disabled",
        widget_allowed_emails: [],
        widget_allowed_domains: [],
      };
    }

    this.renderWidgetForm(container, settings);
  }

  private renderWidgetForm(container: HTMLElement, settings: WidgetSettings): void {
    const enabled = settings.widget_snippet_enabled === true;
    const mode = settings.widget_page_mode || "disabled";
    const emails = (settings.widget_allowed_emails || []).join("\n");
    const domains = (settings.widget_allowed_domains || []).join("\n");
    const privateDisabled = mode === "private" ? "" : "disabled";
    const slug = settings.slug || "";
    const pageUrl = settings.page_url || (slug ? `https://${slug}.confessa.by` : "");
    const snippetCode =
      settings.snippet_code ||
      (slug ? `<script src="${pageUrl}/widget/v1.js" data-tenant-slug="${slug}"></script>` : "");

    const sectionStyle =
      "background: var(--c-surf); padding: 24px; border-radius: 8px; border: 1px solid var(--c-line); max-width: 640px; margin-bottom: 20px;";
    const copyBtnStyle =
      "padding: 8px 14px; background: var(--c-line); color: var(--c-ink); border: none; border-radius: 6px; font-weight: 600; cursor: pointer; font-size: 13px;";

    container.innerHTML = `
      <h2 style="margin: 0 0 20px 0; font-size: 22px;">Widget Settings</h2>

      <div style="${sectionStyle}">
        <h3 style="margin: 0 0 16px 0; font-size: 16px; color: var(--c-ink-2);">Site snippet</h3>
        <div style="margin-bottom: 20px;">
          <label style="display: flex; align-items: center; gap: 10px; font-size: 14px; cursor: pointer;">
            <input type="checkbox" id="widget-enabled" ${enabled ? "checked" : ""} />
            Enable embeddable snippet (/widget/v1.js)
          </label>
        </div>
        <div>
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Embed code (paste into your site)</label>
          <textarea id="widget-snippet-code" readonly style="width: 100%; box-sizing: border-box; height: 72px; padding: 10px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-accent-ink); font-family: monospace; font-size: 13px;">${escapeHtml(snippetCode)}</textarea>
          <button id="widget-copy-snippet" style="margin-top: 8px; ${copyBtnStyle}" ${snippetCode ? "" : "disabled"}>Copy snippet</button>
        </div>
      </div>

      <div style="${sectionStyle}">
        <h3 style="margin: 0 0 16px 0; font-size: 16px; color: var(--c-ink-2);">Chat page</h3>
        <div style="margin-bottom: 20px;">
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Page URL</label>
          <div style="display: flex; gap: 8px; align-items: center;">
            <input id="widget-page-url" readonly value="${escapeHtml(pageUrl)}" style="flex: 1; box-sizing: border-box; padding: 10px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-accent-ink); font-family: monospace; font-size: 13px;" />
            <a id="widget-open-page" href="${escapeHtml(pageUrl)}" target="_blank" rel="noopener" style="padding: 8px 14px; background: var(--c-accent); color: var(--c-on-accent); border-radius: 6px; font-weight: 600; font-size: 13px; text-decoration: none; ${pageUrl ? "" : "pointer-events: none; opacity: 0.5;"}">Open</a>
            <button id="widget-copy-url" style="${copyBtnStyle}" ${pageUrl ? "" : "disabled"}>Copy</button>
          </div>
        </div>

        <div style="margin-bottom: 20px;">
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Chat page mode</label>
          <select id="widget-mode" style="width: 100%; box-sizing: border-box; padding: 10px 12px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-size: 14px;">
            <option value="disabled" ${mode === "disabled" ? "selected" : ""}>Disabled (hidden)</option>
            <option value="public" ${mode === "public" ? "selected" : ""}>Public (available to everyone)</option>
            <option value="private" ${mode === "private" ? "selected" : ""}>Private (allowlist / magic-link)</option>
          </select>
        </div>

        <div style="margin-bottom: 20px;">
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Allowed emails (one per line)</label>
          <textarea id="widget-emails" ${privateDisabled} style="width: 100%; box-sizing: border-box; height: 100px; padding: 10px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-family: monospace; font-size: 13px;">${escapeHtml(emails)}</textarea>
        </div>

        <div style="margin-bottom: 20px;">
          <label style="display: block; font-size: 13px; margin-bottom: 6px; color: var(--c-ink-2);">Allowed email domains (magic-link, one per line)</label>
          <textarea id="widget-domains" ${privateDisabled} style="width: 100%; box-sizing: border-box; height: 100px; padding: 10px; background: var(--c-field); border: 1px solid var(--c-line); border-radius: 6px; color: var(--c-ink); font-family: monospace; font-size: 13px;">${escapeHtml(domains)}</textarea>
        </div>
      </div>

      <div style="max-width: 640px;">
        <button id="widget-save-btn" style="padding: 10px 20px; background: var(--c-accent); color: var(--c-on-accent); border: none; border-radius: 6px; font-weight: 600; cursor: pointer;">Save</button>
        <div id="widget-msg" style="margin-top: 12px; font-size: 13px;"></div>
      </div>
    `;

    const modeSelect = document.getElementById("widget-mode") as HTMLSelectElement;
    const emailsEl = document.getElementById("widget-emails") as HTMLTextAreaElement;
    const domainsEl = document.getElementById("widget-domains") as HTMLTextAreaElement;

    modeSelect.onchange = () => {
      const isPrivate = modeSelect.value === "private";
      emailsEl.disabled = !isPrivate;
      domainsEl.disabled = !isPrivate;
    };

    const copySnippetBtn = document.getElementById("widget-copy-snippet") as HTMLButtonElement | null;
    if (copySnippetBtn) {
      copySnippetBtn.onclick = async () => {
        await this.copyToClipboard(snippetCode);
        copySnippetBtn.textContent = "Copied!";
        setTimeout(() => (copySnippetBtn.textContent = "Copy snippet"), 1500);
      };
    }
    const copyUrlBtn = document.getElementById("widget-copy-url") as HTMLButtonElement | null;
    if (copyUrlBtn) {
      copyUrlBtn.onclick = async () => {
        await this.copyToClipboard(pageUrl);
        copyUrlBtn.textContent = "Copied!";
        setTimeout(() => (copyUrlBtn.textContent = "Copy"), 1500);
      };
    }

    const saveBtn = document.getElementById("widget-save-btn") as HTMLButtonElement;
    const msg = document.getElementById("widget-msg")!;
    saveBtn.onclick = async () => {
      msg.style.color = "var(--c-muted)";
      msg.textContent = "Saving…";
      const payload: WidgetSettings = {
        widget_snippet_enabled: (document.getElementById("widget-enabled") as HTMLInputElement).checked,
        widget_page_mode: modeSelect.value as WidgetSettings["widget_page_mode"],
        widget_allowed_emails: this.parseList(emailsEl.value),
        widget_allowed_domains: this.parseList(domainsEl.value),
      };
      try {
        const saveRes = await this.apiRequest("/api/v1/admin/widget-settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: jsonSafe(payload),
        });
        if (saveRes.ok) {
          const updated: WidgetSettings = await saveRes.json();
          // The PUT response echoes only the editable fields; carry the read-only
          // slug/page_url/snippet_code forward so the snippet and link stay visible.
          this.renderWidgetForm(container, {
            ...updated,
            slug: updated.slug ?? settings.slug,
            page_url: updated.page_url ?? settings.page_url,
            snippet_code: updated.snippet_code ?? settings.snippet_code,
          });
          const newMsg = document.getElementById("widget-msg")!;
          newMsg.style.color = "var(--c-ok)";
          newMsg.textContent = "Settings saved.";
        } else {
          let errText = `Failed to save (HTTP ${saveRes.status}).`;
          try {
            const err = await saveRes.json();
            if (err && err.error) errText = err.error;
          } catch {}
          msg.style.color = "var(--c-danger)";
          msg.textContent = errText;
        }
      } catch {
        msg.style.color = "var(--c-danger)";
        msg.textContent = "Network error while saving.";
      }
    };
  }

  private async copyToClipboard(text: string): Promise<void> {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // Fallback for insecure contexts / older browsers.
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy");
      } catch {}
      document.body.removeChild(ta);
    }
  }

  private parseList(raw: string): string[] {
    return raw
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter((s) => s.length > 0);
  }


  private wireFileManagerEvents(): void {
    const uploadBtn = document.getElementById("upload-btn");
    const fileInput = document.getElementById("file-upload-input") as HTMLInputElement;
    if (uploadBtn && fileInput) {
      uploadBtn.onclick = () => fileInput.click();
      fileInput.onchange = async () => {
        const files = Array.from(fileInput.files || []);
        fileInput.value = ""; // allow re-selecting the same file
        await this.uploadFiles(files);
      };
    }

    const dropZone = document.getElementById("drop-zone");
    if (dropZone) {
      dropZone.ondragover = (e) => {
        e.preventDefault();
        dropZone.style.borderColor = "var(--c-accent)";
      };
      dropZone.ondragleave = () => {
        dropZone.style.borderColor = "var(--c-line)";
      };
      dropZone.ondrop = async (e) => {
        e.preventDefault();
        dropZone.style.borderColor = "var(--c-line)";
        await this.uploadFiles(Array.from(e.dataTransfer?.files || []));
      };
    }

    document.querySelectorAll(".delete-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        const id = (e.currentTarget as HTMLElement).getAttribute("data-id");
        if (confirm("Delete document and all chunks?")) {
          await this.apiRequest(`/api/v1/admin/documents/${id}`, { method: "DELETE" });
          await this.renderCurrentTab();
        }
      });
    });

    document.querySelectorAll(".reindex-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        const id = (e.currentTarget as HTMLElement).getAttribute("data-id");
        await this.apiRequest(`/api/v1/admin/documents/${id}/reindex`, { method: "POST" });
        await this.renderCurrentTab();
      });
    });

    document.querySelectorAll(".reclass-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        const id = (e.currentTarget as HTMLElement).getAttribute("data-id");
        const currentLevel = (e.currentTarget as HTMLElement).getAttribute("data-level");
        const newLevel = prompt("Enter new Access Level (0: Public, 1: Internal, 2: Confidential, 3: Strict):", currentLevel || "0");
        if (newLevel !== null) {
          const res = await this.apiRequest(`/api/v1/admin/documents/${id}/reclassify`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: jsonSafe({ access_level: parseInt(newLevel, 10) }),
          });
          if (!res.ok) {
            alert(`Reclassify failed (HTTP ${res.status}): ${await describeError(res)}`);
          }
          await this.renderCurrentTab();
        }
      });
    });
  }

  private setUploadStatus(html: string, color = "var(--c-muted)"): void {
    this.uploadStatus = { html, color };
    this.paintUpload();
  }

  private paintUpload(): void {
    const el = document.getElementById("upload-status");
    if (el) {
      el.style.color = this.uploadStatus.color;
      el.innerHTML = this.uploadStatus.html;
    }
    const btn = document.getElementById("upload-btn") as HTMLButtonElement | null;
    if (btn) {
      btn.disabled = this.uploading;
      btn.textContent = this.uploading ? "Uploading..." : "+ Upload Files";
    }
  }

  private async uploadFiles(files: File[]): Promise<void> {
    if (files.length === 0 || this.uploading) return;
    const errors: string[] = [];
    const valid: File[] = [];
    const policy = this.uploadPolicy;
    const allowed = policy?.allowed_extensions || UPLOAD_EXTENSIONS;
    if (policy && files.length > policy.max_files) {
      this.setUploadStatus(
        `❌ Too many files: ${files.length}. The platform allows at most ${policy.max_files} files per upload.`,
      );
      return;
    }
    for (const f of files) {
      const ext = f.name.includes(".") ? f.name.slice(f.name.lastIndexOf(".")).toLowerCase() : "";
      if (f.size === 0) errors.push(`${f.name}: file is empty`);
      else if (policy && f.size > policy.max_bytes)
        errors.push(`${f.name} (${(f.size / 1048576).toFixed(1)} MB) exceeds the limit. ${policy.limit_description}`);
      else if (!allowed.includes(ext)) errors.push(`${f.name}: unsupported type ${ext || "(none)"}`);
      else valid.push(f);
    }

    if (policy?.storage_quota_bytes !== undefined && valid.length > 0) {
      let used = policy.storage_used_bytes || 0;
      const fits: File[] = [];
      for (const f of valid) {
        if (used + f.size <= policy.storage_quota_bytes) {
          used += f.size;
          fits.push(f);
        } else {
          errors.push(`${f.name}: does not fit into the organization storage. ${policy.storage_description || ""}`);
        }
      }
      valid.splice(0, valid.length, ...fits);
    }

    let uploaded = 0;
    if (valid.length > 0) {
      const levelSel = document.getElementById("upload-access-level") as HTMLSelectElement | null;
      const fd = new FormData();
      for (const f of valid) fd.append("files", f, f.name);
      fd.append("access_level", levelSel?.value || "0");

      this.uploading = true;
      this.setUploadStatus(`⏳ Uploading ${valid.length} file(s)…`);
      try {
        // No manual Content-Type: the browser sets the multipart boundary.
        const res = await this.apiRequest("/api/v1/admin/documents/upload", { method: "POST", body: fd });
        let data: any = null;
        try {
          data = await res.json();
        } catch {}
        const results: any[] = data?.results || [];
        for (const r of results) {
          if (r.status === "ok") uploaded++;
          else errors.push(`${r.file_name}: ${r.error}`);
        }
        if (!res.ok && results.length === 0) {
          errors.push(
            res.status === 413 && !data
              ? "Upload rejected by the network gateway (proxy request-size limit), not by the platform policy. Contact your administrator."
              : `Upload failed (${res.status}): ${data?.error || res.statusText}`,
          );
        }
      } catch (err) {
        errors.push(`Network error: ${(err as Error).message}`);
      } finally {
        this.uploading = false;
        this.paintUpload();
      }
    }

    if (uploaded > 0) {
      await this.renderCurrentTab();
    }
    const parts: string[] = [];
    if (uploaded > 0) parts.push(`✅ Uploaded ${uploaded} file(s), processing has started.`);
    if (errors.length > 0) parts.push(`❌ ${errors.map(escapeHtml).join("<br>❌ ")}`);
    this.setUploadStatus(parts.join("<br>"), errors.length > 0 ? "var(--c-danger)" : "var(--c-ok)");
    if (uploaded > 0) this.startDocumentPolling();
  }

  private renderStorageBar(): string {
    const p = this.uploadPolicy;
    if (!p || p.storage_quota_bytes === undefined) return "";
    const pct = Math.min(100, p.storage_used_percent || 0);
    const color = pct >= 95 ? "var(--c-danger)" : pct >= 80 ? "#d9a400" : "var(--c-ok)";
    const usedGb = ((p.storage_used_bytes || 0) / 1073741824).toFixed(2);
    return `<div style="margin: -12px 0 24px 0; font-size: 13px;" title="${escapeHtml(p.storage_description || "")}">
      Storage: ${usedGb} of ${p.storage_quota_gb} GB (${pct}%)
      <div style="height: 8px; background: var(--c-line); border-radius: 4px; margin-top: 4px;">
        <div style="height: 8px; width: ${pct}%; background: ${color}; border-radius: 4px;"></div>
      </div>
    </div>`;
  }

  private startDocumentPolling(): void {
    if (this.docPollTimer) return;
    this.docPollTimer = window.setInterval(async () => {
      // Keep polling across tab switches; DOM updates below are no-ops when the Files tab is hidden.
      await this.loadDocuments();
      for (const d of this.documents) {
        const row = document.querySelector(`.reindex-btn[data-id="${d.id}"]`)?.closest("tr");
        const cell = row?.querySelector("td.doc-progress") as HTMLElement | null;
        if (cell) cell.innerHTML = renderProgress(d);
        const chunks = row?.querySelector("td:nth-child(4)");
        if (chunks) chunks.textContent = `${d.parent_chunk_count} / ${d.child_chunk_count}`;
      }
      if (!this.documents.some((d) => d.status === "pending" || d.status === "processing")) {
        window.clearInterval(this.docPollTimer);
        this.docPollTimer = 0;
      }
    }, 3000);
  }

  private async loadStats(): Promise<void> {
    const [res, qRes] = await Promise.all([
      this.apiRequest("/api/v1/admin/dashboard"),
      this.apiRequest("/api/v1/admin/queue"),
    ]);
    this.stats = null;
    this.queue = [];
    if (res.ok) this.stats = await res.json();
    else this.loadErrors.dashboard = await describeError(res);
    if (qRes.ok) this.queue = await qRes.json();
  }

  private async loadDocuments(): Promise<void> {
    const policyPromise = this.apiRequest("/api/v1/admin/upload-policy")
      .then(async (pr) => {
        if (pr.ok) this.uploadPolicy = await pr.json();
      })
      .catch(() => {});
    const [res] = await Promise.all([
      this.apiRequest("/api/v1/admin/documents?per_page=100"),
      policyPromise,
    ]);
    if (res.ok) {
      const data = await res.json();
      this.documents = data.items || [];
    } else {
      this.loadErrors.files = await describeError(res);
    }
  }

  private async loadLicense(): Promise<void> {
    const [res, fpRes] = await Promise.all([
      this.apiRequest("/api/v1/admin/license"),
      this.apiRequest("/api/v1/admin/license/fingerprint"),
    ]);
    this.license = null;
    this.fingerprint = null;
    if (res.ok) this.license = await res.json();
    else this.loadErrors.license = await describeError(res);
    if (fpRes.ok) this.fingerprint = await fpRes.json();
  }

  private async loadAudit(): Promise<void> {
    this.auditLogs = [];
    const res = await this.apiRequest("/api/v1/admin/audit?per_page=100");
    if (res.ok) {
      const data = await res.json();
      this.auditLogs = data.items || [];
    } else {
      this.loadErrors.audit = await describeError(res);
    }
  }

  private async loadAccessData(): Promise<void> {
    const [uRes, gRes, cRes] = await Promise.all([
      this.apiRequest("/api/v1/admin/users"),
      this.apiRequest("/api/v1/admin/groups"),
      this.apiRequest("/api/v1/admin/collections"),
    ]);
    this.users = [];
    this.groups = [];
    this.collections = [];
    if (uRes.ok) this.users = (await uRes.json()).items || [];
    if (gRes.ok) this.groups = (await gRes.json()).items || [];
    if (cRes.ok) this.collections = (await cRes.json()).items || [];
    const failed = [uRes, gRes, cRes].find((r) => !r.ok);
    if (failed) this.loadErrors.access = await describeError(failed);
  }
}

async function describeError(res: Response): Promise<string> {
  let detail = "";
  try {
    const body = await res.json();
    detail = body?.message || body?.error || body?.detail || "";
  } catch {}
  if (res.status === 403) return `Access denied (HTTP 403): your role cannot view this section. ${detail}`;
  if (res.status === 404) return `API endpoint not found (HTTP 404). ${detail}`;
  return `Failed to load data (HTTP ${res.status}). ${detail}`;
}




function sectionHeader(title: string, description: string): string {
  return `
    <h2 style="margin: 0 0 6px 0; font-size: 22px;">${title}</h2>
    <p style="margin: 0 0 20px 0; color: var(--c-muted); font-size: 14px; max-width: 820px;">${description}</p>
  `;
}

function errorBox(message: string | undefined): string {
  if (!message) return "";
  return `<div class="load-error" style="background: var(--c-surf); border: 1px solid var(--c-danger); color: var(--c-danger); padding: 12px 16px; border-radius: 8px; margin-bottom: 20px; font-size: 14px;">${escapeHtml(message)}</div>`;
}

function emptyRow(cols: number, text: string): string {
  return `<tr><td colspan="${cols}" style="padding: 18px 14px; text-align: center; color: var(--c-muted);">${text}</td></tr>`;
}

function statCard(label: string, value: string | number, color: string): string {
  return `
    <div style="background: var(--c-surf); padding: 20px; border-radius: 8px; border: 1px solid var(--c-line);">
      <div style="color: var(--c-muted); font-size: 13px;">${label}</div>
      <div style="font-size: 28px; font-weight: 700; color: ${color}; margin-top: 4px;">${value}</div>
    </div>
  `;
}

function fmtBytes(n: number): string {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  return `${(n / Math.pow(1024, i)).toFixed(i ? 1 : 0)} ${units[i]}`;
}

function jsonSafe(obj: unknown): string {
  return JSON.stringify(obj);
}

function escapeHtml(str: string): string {
  return str.replace(/[&<>"']/g, (m) => {
    switch (m) {
      case "&":
        return "&amp;";
      case "<":
        return "&lt;";
      case ">":
        return "&gt;";
      case '"':
        return "&quot;";
      case "'":
        return "&#039;";
      default:
        return m;
    }
  });
}

const root = document.getElementById("app");
if (root) {
  const app = new AdminSPA(root);
  app.init();
}

export {};
