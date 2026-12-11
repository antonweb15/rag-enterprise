# Confessa — brand and styles

Single source of truth for the visual style. Sources (PNG brand-guide drafts) are kept privately
in `ops/private/brand-drafts/` and are not published in git.

## Final palette - Aura (source of truth: `ops/private/brand-drafts/confessa-brand-final.png`)
All product surfaces (chat page, widget, landing, service screens) use this palette.
Older palettes below (Jade & Cloud, Navy & Ivory) are historical drafts and must not be used for new work.

| Token   | Light     | Dark      | Role                                  |
|---------|-----------|-----------|---------------------------------------|
| bg      | `#F5F4F0` | `#0F0F12` | page background, input fields         |
| surface | `#FFFFFF` | `#18181D` | cards, chat window                    |
| text    | `#0F0F12` | `#F5F4F0` | primary text                          |
| muted   | `#6B6A66` | `#A1A1AA` | secondary text, placeholders          |
| line    | `#E5E3DD` | `#2C2C35` | borders                               |
| accent  | `#2F2FE0` | `#6B6BFF` | primary buttons, user bubbles, focus  |
| aura    | `#B9B5FF` | `#2F2FE0` | soft glow, mark gradient              |
| spark   | `#D4FF3A` | `#D4FF3A` | dots and badges only, <= 3% of a screen |

Typography: Geist / Satoshi for logo and UI (lowercase wordmark `confessa`), Instrument Serif for quotes only.
Mark: a soft "breathing" blob with an aura -> accent gradient. Tagline: "Here you will be heard."
Dark theme: text on surfaces keeps >= 4.5:1 contrast; bot bubbles `#23232B` on `#18181D`.

## Positioning
- Name: **Confessa**. Tagline: "A space where you can speak".
- Tone of voice: calm, caring, no pressure or judgement; short and human; gender- and age-neutral.
- The primary call to action is a verb: "Tell".

## Mark
- A minimal continuous spiral — the "loop of trust" (a conversation going inward). One stroke, recognisable silhouette.
- Uses: favicon, avatar, horizontal lock-up "mark + wordmark".
- The wordmark is set in the heading serif (Fraunces).
- Don't: change proportions, outline, add shadows or gradients, place on busy backgrounds below WCAG AA contrast.
- Minimum touch / clickable size — 44×44 px.

## Palettes
The guide has three directions. **The product (widget, admin, widget page) uses 03 Jade & Cloud.**
01 Mocha is the guide's recommended direction (fallback), 02 Navy & Ivory is an alternative.

### 03 Jade & Cloud — used in the product
| Role | Light | Dark |
|---|---|---|
| bg | `#EEF3F1` | `#0C1512` |
| surface | `#FBFDFC` | `#13201C` |
| primary (jade) | `#2E706D` (hover `#255C59`) | `#4FB39B` (hover `#7FCDB9`) |
| ink (text) | `#14201C` | `#E7F0EC` |
| muted | `#5E7169` | `#8AA096` |
| border | `#D6E0DC` / `#CDD8D3` | `#26332E` / `#3A4A43` |

Where in code:
- `apps/widget/src/main.ts` — CSS variables `--rag-primary`, `--rag-primary-hover`, `--rag-bg`, `--rag-text`,
  `--rag-border`, `--rag-msg-bot` (`#EEF3F1`), `--rag-msg-user` (`#2E706D`), `--rag-msg-user-text` (`#FBFDFC`).
- `services/api/widget_app.py` — `--jade`, `--jade-hover`, `--ink`, `--cloud`, `--surf`, secondary text `#415049`.
- `apps/admin/src/main.ts` — dark theme: bg `#0C1512`, surfaces `#13201C`, borders `#26332E`,
  text `#B9C7C0` / `#D6E0DC`, muted `#8AA096`, accent `#4FB39B`, buttons `#2E706D`.

### 01 Mocha (recommended by the guide)
| Role | Light | Dark |
|---|---|---|
| bg | `#F2ECE4` | `#17120E` |
| surface | `#FBF7F1` | `#211A15` |
| accent | `#9A6A4F` mocha | `#C08A6E` clay |
| ink | `#221C17` | `#F1E9DF` |
| muted | `#8A7E70` | `#A89B8B` |

### 02 Navy & Ivory
| Role | Light | Dark |
|---|---|---|
| bg | `#EFF1F5` | `#0C121C` |
| surface | `#FFFFFF` | `#141C2A` |
| accent | `#1E3A5F` navy | `#6E8FC7` steel |
| ink | `#10233E` | `#E8EDF5` |
| muted | `#5C6882` | `#8A97AD` |

### Utility colors (admin)
| Role | Color |
|---|---|
| error | `#EF4444`, dark error bg `#7F1D1D`, text `#FECACA`, `#B91C1C` |
| success | `#10B981` |
| warning | `#F59E0B`, `#A16207` |
| special tag | `#A855F7` |
| neutrals (widget) | `#64748B`, `#475569`, `#CBD5E1`, `#E2E8F0`, `#FFFFFF` |

### Landing (`apps/landing/index.html`)
Uses the final Aura palette (light + dark via `prefers-color-scheme`): `--bg`, `--surface`, `--text`, `--muted`, `--line`,
`--accent` map to bg / surface / ink / muted / border / primary above; `--aura` `#A9D8CB` / `#255C59` and
`--spark` `#7FCDB9` are soft jade glows.

### Chat page (`services/api/widget_app.py`)
Full-screen layout: header with the spiral mark + "Confessa" wordmark, the widget mounted with
`data-layout="page"` as a centred column (max 760 px, radius 26 px). Light/dark follow the system theme;
service screens (sign-in, invalid link, not activated) are cards with the mark.

## Typography
- Headings and wordmark: **Fraunces** → `Instrument Serif` → `Georgia` → serif (`--rag-serif`).
- Body and UI: grotesque (guide: Hanken Grotesk / General Sans); code currently uses the system stack
  `-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif`.
- Numbers, keys, codes: monospace (`Menlo`, in code `monospace`).
- Body text size — 16 px and up.

## Principles
- 60-30-10 rule: 60% background, 30% surfaces and text, 10% accent. 2–3 colors per screen.
- WCAG AA contrast — at least 4.5:1 for text.
- Radii: 14 / 20 / 26 px. Touch targets — 44×44 px and up. The mark is a single shape.
- Every direction has a light and a dark theme.

## Tenant branding (white-label)
Configured in the admin panel and validated in `packages/rag_core/channels/branding.py`:
- `primary_color` — 6-digit HEX (`#RRGGBB`), otherwise error `primary_color must be a 6-digit hex color`.
  Overrides `--rag-primary` in the widget (`apps/widget`) and on the widget page (`services/api/widget_app.py`).
- Other branding fields (name, greeting, etc.) — see the model in `branding.py`.
- Default when the tenant sets nothing: accent `#2F2FE0`.

## How to change the style
1. Update colors and fonts here.
2. Change CSS variables in `apps/widget/src/main.ts`, `services/api/widget_app.py`, `apps/admin/src/main.ts`, `apps/landing/index.html`.
3. Do not introduce new HEX values in code without recording them in this file.
