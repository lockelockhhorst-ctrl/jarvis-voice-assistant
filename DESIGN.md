---
name: Murdock Dunkin
description: Audio-reaktives Portal-Orb-Overlay für einen persönlichen KI-Assistenten
colors:
  solar-amber: "#ffb830"
  solar-flare: "#ffd060"
  solar-gold: "#ff9c30"
  solar-ember: "#ff7c10"
  solar-yellow: "#ffce5a"
  solar-glow: "#ffd76b"
  solar-white: "#fff5d0"
  spark-white: "#fff5d8"
  murdock-voice: "#ffe79a"
  user-voice: "#f0d8a4"
  speaking-white: "#ffffff"
  void-scrim: "rgba(0, 0, 0, 0.55)"
  void-scrim-focus: "rgba(0, 0, 0, 0.78)"
  solar-amber-muted: "rgba(255, 200, 100, 0.65)"
  neutral-text: "#e0e0e0"
typography:
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.35
    letterSpacing: "0.2px"
  transcript:
    fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.35
    letterSpacing: "0.2px"
rounded:
  pill: "18px"
spacing:
  sm: "14px"
  md: "16px"
components:
  chat-input:
    backgroundColor: "{colors.void-scrim}"
    textColor: "{colors.murdock-voice}"
    rounded: "{rounded.pill}"
    padding: "8px 14px"
  chat-input-focus:
    backgroundColor: "{colors.void-scrim-focus}"
    textColor: "{colors.murdock-voice}"
    rounded: "{rounded.pill}"
---

# Design System: Murdock Dunkin

## Overview

**Creative North Star: "The Sanctum Portal"**

Murdock hat keine Fenster, keine Chrome, keine Buttons — er hat ein einziges Objekt: einen rotierenden Mandala-Ring aus Speichen, Kreisen und Funken, der wie ein Doctor-Strange-Sanctum-Portal auf transparentem Grund über Desktop, Spiel oder Stream schwebt. Die Ästhetik ist minimal, scharf und mystisch: keine Dekoration außerhalb des Portals selbst, keine zweite Form-Sprache. Jede sichtbare Linie ist entweder Teil des Portals oder direkt an Sprache/Zuhören gebunden.

Die Reaktionsfähigkeit ist der Punkt, nicht ein Zusatz: Lautstärke treibt `--intensity` (0–1), das direkt Stroke-Breite, Opacity und Skalierung des gesamten Portals moduliert. Es gibt keinen ruhenden Zustand, der nicht bereits leise atmet.

**Key Characteristics:**
- Ein einziges Signature-Element (das Portal), keine Sekundär-Komponenten außer dem Chat-Input
- Vollständig transparenter Hintergrund — das UI liegt immer über etwas anderem, nie auf eigener Fläche
- Tiefe ausschließlich über Glow, niemals über Kastenschatten
- Vier klar unterscheidbare Zustände (idle/listening/thinking/speaking) statt einem generischen Hover/Active-Paar

## Colors

Eine einzige Solar-Familie — Gold über Amber bis Ember —, die von innen (hell) nach außen (dunkler, wärmer) über das Portal ausfächert; Weiß ist reserviert für den aktiven Sprechzustand.

### Primary
- **Solar Amber** (`#ffb830`): Der Ruhezustand-Ring (`.ring`) und die Chat-Input-Umrandung — Murdocks Grundfarbe, wenn er weder zuhört noch spricht.

### Secondary
- **Solar Flare** (`#ffd060`) → **Solar Gold** (`#ff9c30`) → **Solar Ember** (`#ff7c10`): Die drei Aura-Ringe (`aura-1/2/3`), von innen nach außen dunkler werdend — der sunburst-artige Bloom hinter dem Portal, dessen Ausdehnung direkt an `--intensity` gekoppelt ist.
- **Solar Yellow** (`#ffce5a`): Die zwölf/acht Speichen (`spokes-a`, `spokes-b`) — heller und gesättigter als der Ring, damit sie im Bloom-Filter durchstechen.
- **Solar Glow** (`#ffd76b`): Ring-Farbe im `thinking`-Zustand — eine wärmere, leicht gedämpfte Variante von Solar Amber.
- **Solar White** (`#fff5d0`): Ring-Farbe im `listening`-Zustand — fast weiß, signalisiert erhöhte Aufmerksamkeit.
- **Spark White** (`#fff5d8`): Eigenständiger, minimal wärmerer Ton für die 20 Funkenpartikel (`.sparks circle`) — bewusst nicht identisch mit Solar White, auch wenn beide fast-weiß sind.

### Tertiary
- **Speaking White** (`#ffffff`): Überschreibt Ring, Spokes, Aura, Sparks und Halo vollständig, sobald Murdock spricht (`!important`). Der einzige Bruch mit der Gold-Familie im ganzen System — bewusst, damit "Murdock spricht gerade" ohne jedes Nachdenken erkennbar ist.

### Neutral
- **Murdock Voice** (`#ffe79a`): Transkript-Zeilen von Murdock selbst sowie Chat-Input-Text — die hellste, wärmste Text-Farbe.
- **User Voice** (`#f0d8a4`): Transkript-Zeilen des Users — bewusst gedämpfter/kühler als Murdocks eigene Zeilen, damit die Stimmen ohne Label unterscheidbar bleiben.
- **Void Scrim** (`rgba(0, 0, 0, 0.55)` / fokussiert `rgba(0, 0, 0, 0.78)`): Der einzige nicht-transparente Flächen-Ton im System — ausschließlich hinter dem Chat-Input, als Lesbarkeits-Scrim.
- **Solar Amber Muted** (`rgba(255, 200, 100, 0.65)`): Placeholder-Text im Chat-Input. Ursprünglich bei 0.45 Deckkraft (~3.2:1 Kontrast, unter WCAG AA); auf 0.65 angehoben (~4.6:1) im Harden-Pass.
- **Neutral Text** (`#e0e0e0`): Basis-Textfarbe auf `html/body`, in der Praxis kaum sichtbar, da Transkript/Chat eigene Farben führen.

### Named Rules
**The Void Rule.** `html`/`body`-Hintergrund ist `transparent` (`rgba(0,0,0,0) !important`) — es gibt keine eigene Bühnenfläche, das Fenster liegt immer über Desktop, Spiel oder Stream. Kein Element außer dem Chat-Scrim darf eine eigene deckende Fläche einführen.

## Typography

**Label Font:** `-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif` (Systemschrift, kein Custom-Webfont)

**Character:** Bewusst unauffällig — die Schrift soll nie mit dem Portal um Aufmerksamkeit konkurrieren. Es gibt keine Display-/Headline-Ebene; alles sichtbare Wort läuft auf einer einzigen kleinen Label-Skala.

### Hierarchy
- **Label** (400, 13px, line-height 1.35, letter-spacing 0.2px): Chat-Input-Text und Placeholder.
- **Transcript** (400, 14px, line-height 1.35, letter-spacing 0.2px): Transkript-Zeilen (User/Murdock) — einen Schritt größer als Label, da frei über beliebigem Hintergrund lesbar sein muss statt in einer umrandeten Eingabe.

### Named Rules
**The Two-Step Rule.** Es gibt genau zwei Textgrößen (Label 13px, Transcript 14px), keine dritte. Neue UI-Texte ordnen sich einer der beiden zu, statt eine neue Stufe zu erfinden, die das minimale System nicht trägt.

## Layout

Fixes, nicht scrollendes Overlay-Fenster (kein responsives Multi-Breakpoint-Layout — das Fenster ist eine feste Desktop-Größe, kein Browser-Tab). Zentrierter Flex-Container (`justify-content: center; align-items: center`) trägt das 240×240px-Portal als alleinigen Fixpunkt der Bühne.

Transkript-Overlay liegt absolut am unteren Rand (16px links/rechts, 60px von unten), maximal 32vh hoch, mit linearem Masken-Fade nach oben (Zeilen verschwinden weich statt hart abgeschnitten zu werden) — neue Zeilen wachsen von unten nach oben (`flex-direction: column-reverse`). Der Chat-Input sitzt darüber, horizontal zentriert, 14px vom unteren Rand, maximal 360px breit.

## Elevation & Depth

Keine einzige `box-shadow` im gesamten System. Tiefe und Betonung entstehen ausschließlich über SVG-`drop-shadow`-Filter, gestapelt in 2–3 Ebenen pro Element (enger, satter Kernschein + weiter, diffuser äußerer Bloom). Der gemeinsame `goldBloom`-Filter (Gaussian-Blur + Merge) liegt zusätzlich über der gesamten Portal-Gruppe.

### Shadow Vocabulary
- **Kernschein** (z. B. `drop-shadow(0 0 4px rgba(255, 210, 110, 0.95))`): Enger, satter Glow direkt an der Linie — macht die Linie selbst heller.
- **Außenbloom** (z. B. `drop-shadow(0 0 16px rgba(220, 110, 20, 0.55))`): Weiter, diffuser Glow — trägt die Farbe in den transparenten Hintergrund hinein.

### Named Rules
**The No-Shadow Rule.** Neue UI-Elemente bekommen niemals `box-shadow`. Betonung und Tiefe entstehen ausschließlich über gestapelte `drop-shadow`-Glows, passend zur jeweiligen Zustandsfarbe.

## Shapes

Reines Radial-System: konzentrische Kreise (8 gestrichelte Ringe mit je eigenem `stroke-dasharray`-Rhythmus), radialer Gradient als Kernglow, Speichen als vom Zentrum ausgehende Linien, Funken als verstreute Punkte. Die einzige Ausnahme ist der Chat-Input als Pill (`border-radius: 18px`) — bewusst die einzige nicht-kreisförmige Form im System, weil Texteingabe keine Kreisform trägt.

### Named Rules
**The Circle Rule.** Neue visuelle Elemente sind kreisförmig/radial oder folgen der Pill-Form des Inputs. Keine Rechtecke, keine Karten, keine eckigen Container.

## Components

### Das Portal (Signature-Komponente)
- **Struktur:** Halo (radialer Gradient-Kern) → drei Aura-Ringe (Sunburst-Bloom) → Portal-Gruppe (8 gestrichelte Ringe + 2 Speichen-Sets + 20 Funken), alle unter einem gemeinsamen `goldBloom`-Filter.
- **Zustände:** `idle` (Ruhe, Solar Amber, gedämpfte Opacity), `listening` (Solar White, gepulster Ring via `listenPulse`-Animation), `thinking` (Solar Glow, statisch), `speaking` (Speaking White auf allen Teilen, Aura-Animation gestoppt — das Portal "friert" farblich ein, während es spricht).
- **Reaktivität:** Jede Kante des Portals ist an `--intensity` (0–1, aus Audio-Pegel) gekoppelt — Stroke-Breite, Opacity und Gesamtskalierung (`transform: scale(calc(1 + var(--intensity) * 0.04))`) atmen live mit.

### Transkript-Zeilen
- **User-Zeile:** Farbe User Voice (`#f0d8a4`), erscheint von unten mit `lineFade`-Einblendung (Opacity + 4px Y-Versatz), verblasst nach Ablauf über 1.2s Opacity-Transition.
- **Murdock-Zeile:** Farbe Murdock Voice (`#ffe79a`), gleiches Verhalten. Unterscheidung zwischen den Stimmen läuft ausschließlich über Farbe, kein Label/Avatar/Präfix.

### Chat-Input
- **Form:** Pill (18px Radius), Void-Scrim-Hintergrund, 1px Solar-Amber-Rand bei 55% Deckkraft.
- **Fokus:** Scrim wird deckender (0.78 statt 0.55), Rand heller (95% statt 55% Deckkraft), zusätzlicher weicher Glow (`box-shadow: 0 0 14px rgba(255, 200, 80, 0.5)` — die einzige box-shadow-Ausnahme im System, bewusst nur hier als Fokus-Indikator statt Tiefe).
- **Placeholder:** Solar Amber bei reduzierter Deckkraft (45%).

## Do's and Don'ts

### Do:
- **Do** neue Zustände/Feedback ausschließlich über Farbwechsel + Glow-Intensität ausdrücken, nie über neue Formen.
- **Do** `--intensity` als einzigen Antrieb für Bewegung/Skalierung nutzen, wenn ein Element auf Audio reagieren soll.
- **Do** Transkript-artige Texte auf der bestehenden 13–14px-Label-Skala und den beiden Voice-Farben halten.

### Don't:
- **Don't** Karten, Panels oder rechteckige Container einführen — das System kennt nur Kreis und Pill.
- **Don't** eine zweite Akzentfarbe außerhalb der Solar-Familie einführen (Speaking White ist die einzige bewusste Ausnahme, reserviert für den Sprechzustand).
- **Don't** sichtbares Chrome (Buttons, Icons, Leisten) über den Chat-Input hinaus ergänzen — jede neue Interaktion muss entweder im Portal selbst oder im Input-Pattern leben.
- **Don't** `box-shadow` für Tiefe verwenden; nur der Input-Fokus-Glow ist als einzige Ausnahme bestätigt.
