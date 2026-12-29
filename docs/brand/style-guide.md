---
title: dead-letter Style Guide
doc_type: style_guide
status: current
last_updated: 2026-12-28
audience:
  - maintainers
  - contributors
scope:
  - docs/brand
---

# dead-letter Style Guide

Brume is the visual language of dead-letter: its palette, typography, and
surface rules for brand assets, images, and any future interface. dead-letter
ships no graphical interface since the local web UI was removed; the component
catalog of that UI remains in the
[style guide at tag v0.5.0](https://github.com/BigCactusLabs/dead-letter/blob/v0.5.0/docs/brand/style-guide.md).

---

## 1. Design Principles

1. **Precision over decoration.** Every surface, label, and line communicates state.
2. **Data-forward hierarchy.** Counts, paths, and status labels are primary content.
3. **Accumulated-edge aesthetic.** Sharp corners, thin separators, and compact spacing create a command-center feel.
4. **Accessible by default.** AA-minded color choices.

---

## 2. Color System

### Core Tokens

| Token | Hex | Role |
|---|---|---|
| `--bg` | `#0d1117` | Background |
| `--panel` | `#161b22` | Panel surface |
| `--panel-hover` | `#1c2128` | Raised surface |
| `--line` | `#30363d` | Borders and separators |
| `--ink` | `#e6edf3` | Primary text |
| `--muted` | `#8b949e` | Secondary text |
| `--faint` | `#484f58` | Faint text |
| `--accent` | `#5870a8` | Primary accents |
| `--accent-2` | `#6b9db5` | Secondary accents |
| `--counter` | `#d8a050` | Counter badges and warning accents |
| `--ok` | `#4d9960` | Success |
| `--warn` | `#d8a050` | Warning |
| `--err` | `#b85a6a` | Error |

### Contrast Reference

Measured against `--bg` (`#0d1117`) and `--panel` (`#161b22`):

| Color | Contrast on `--bg` | Contrast on `--panel` | Notes |
|---|---|---|---|
| `--ink` (`#e6edf3`) | 16.02:1 | 14.64:1 | AAA body text |
| `--muted` (`#8b949e`) | 6.15:1 | 5.62:1 | AA for secondary text |
| `--accent` (`#5870a8`) | 3.87:1 | 3.54:1 | Border/large text use |
| `--accent-2` (`#6b9db5`) | 6.41:1 | 5.86:1 | AA info text |
| `--counter` (`#d8a050`) | 8.17:1 | 7.47:1 | High-visibility metric text |

Rule: avoid `--accent` for small body copy on panel backgrounds; prefer `--ink` or `--accent-2`.

---

## 3. Typography

### Font Stacks

```css
--sans: Inter, "Geist", system-ui, -apple-system, sans-serif;
--mono: "IBM Plex Mono", "Source Code Pro", "Fira Mono", Menlo, Consolas, monospace;
```

### Scale

| Token | Size |
|---|---|
| `--font-size-2xs` | `0.6rem` |
| `--font-size-xs` | `0.65rem` |
| `--font-size-sm` | `0.75rem` |
| `--font-size-base` | `0.85rem` |
| `--font-size-lg` | `0.95rem` |

Usage guidance:
- Sans for titles and labels.
- Mono for counts, status labels, and file-like metadata.
- Keep heading hierarchy tight; Brume favors compact vertical rhythm.

---

## 4. Spacing

| Token | Value |
|---|---|
| `--space-1` | `3px` |
| `--space-2` | `6px` |
| `--space-3` | `8px` |
| `--space-4` | `12px` |
| `--space-6` | `16px` |

---

## 5. Borders, Radius, and Surfaces

- Corner radius is intentionally zero across panels.
- Standard border is `1px solid var(--line)`.
- Surfaces are flat solids only; no gradient or orb background treatment in Brume.

---

## 6. Do and Do Not

Do:
- Prefer panel-based composition with thin lines and compact spacing.
- Keep status data visible and legible with mono typography.
- Use semantic colors (`--ok`, `--warn`, `--err`) for status.

Do not:
- Reintroduce warm light palettes, rounded cards, gradients, or decorative glows.
- Use large spacing scales that break the dense command-center rhythm.

---

## 7. Brand Mark

This section covers the production mascot and assets.

### Primary Mark

The Carrier bust portrait (`docs/brand/sources/logo-mark-source.png`, job `0b2b0da1`). Hooded cybernetic mail carrier with amber ring-eyes, twin antennae, gray cloak with circuit board panels. Used for README hero, GitHub avatar, package page.

### Favicon Set

Angular hood + amber eyes (job `07796a30` exports). The export set is in `docs/brand/production/`:

| File | Size | Context |
|---|---|---|
| `favicon-192x192.png` | 192×192 | Android/PWA, Apple touch icon |
| `favicon-32x32.png` | 32×32 | Standard browser favicon |
| `favicon-128x128.png` | 128×128 | Chrome Web Store, high-DPI |
| `favicon-64x64.png` | 64×64 | Windows site tiles |
| `favicon.ico` | 16/32/48 | Legacy multi-size bundle |

No SVG fallback — Midjourney raster output has atmospheric depth that SVG cannot reproduce.

### Mascot Color Mapping

The mascot palette maps directly to Brume tokens:

| Mascot Element | Token | Hex |
|---|---|---|
| Cloak body | `--panel` / `--faint` | `#161b22` / `#484f58` |
| Face void | `--bg` | `#0d1117` |
| Eyes (ring + glow) | `--counter` | `#d8a050` |
| Hood trim, piping | `--accent` | `#5870a8` |
| Borders, seam lines | `--line` | `#30363d` |
| Hardware panel surface | `--panel` | `#161b22` |

**Color rule:** The mascot uses exactly two accent colors — amber (`--counter`) and steel blue (`--accent`). Teal (`--accent-2`), rose (`--err`), and green (`--ok`) are reserved for status and do not appear on the character.

**Favicon color note:** The favicon source renders blue hood trim closer to cyan than canonical `--accent`. Acceptable at favicon scale — subpixel detail reads as "cool accent" without being color-pickable.

### Postmark Seal (Archived)

The original postmark seal (`DL` center, concentric rings, "DEAD LETTER / OFFICE" arc text) is no longer in use. It remains in git history and is available for future typographic or watermark contexts.
