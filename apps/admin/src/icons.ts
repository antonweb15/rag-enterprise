// Line icons, 24x24, Lucide-style paths (https://lucide.dev, ISC License).
// Colour comes from `currentColor`, so icons follow light/dark theme automatically.

export type IconName =
  | "dashboard" | "files" | "chunks" | "access" | "license"
  | "audit" | "playground" | "widget" | "box" | "cloud";

const ICON_PATHS: Record<IconName, string> = {
  dashboard: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
  files: '<path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
  chunks: '<path d="m12 2 9 5-9 5-9-5 9-5Z"/><path d="m3 12 9 5 9-5"/><path d="m3 17 9 5 9-5"/>',
  access: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><rect x="9" y="11" width="6" height="5" rx="1"/><path d="M10 11V9a2 2 0 0 1 4 0v2"/>',
  license: '<circle cx="7.5" cy="15.5" r="4.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
  audit: '<path d="M9 6h11"/><path d="M9 12h11"/><path d="M9 18h11"/><path d="m3 6 1 1 2-2"/><path d="m3 12 1 1 2-2"/><path d="m3 18 1 1 2-2"/>',
  playground: '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>',
  widget: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2Z"/>',
  box: '<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5"/><path d="M12 13v8"/>',
  cloud: '<path d="M17.5 19H8a6 6 0 1 1 5.7-8h.8a4.5 4.5 0 1 1 3 8Z"/>',
};

export function icon(name: IconName, size = 18): string {
  return `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[name]}</svg>`;
}

const NAV_CSS = `
.ico{flex:none;pointer-events:none}
.nav-item{display:flex;align-items:center;gap:10px;padding:9px 12px;margin-bottom:2px;border-radius:6px;cursor:pointer;font-size:14px;font-weight:500;color:var(--c-ink-2);background:transparent;transition:background .15s,color .15s}
.nav-item .ico{color:var(--c-muted);transition:color .15s}
.nav-item:hover{background:var(--c-line)}
.nav-item:hover .ico{color:var(--c-ink-2)}
.nav-item.is-active{background:var(--c-accent);color:var(--c-on-accent)}
.nav-item.is-active .ico{color:currentColor}
.mode-badge{display:inline-flex;align-items:center;gap:4px}
`;

export function injectIconStyles(): void {
  if (document.getElementById("confessa-icon-styles")) return;
  const style = document.createElement("style");
  style.id = "confessa-icon-styles";
  style.textContent = NAV_CSS;
  document.head.appendChild(style);
}
