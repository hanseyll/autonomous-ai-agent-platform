---
name: Agent run console
colors:
  paper: "#f6f5f1"        # page background (warm)
  surface: "#fffefb"      # panels, inputs
  sunken: "#eeece6"       # code blocks, table head
  ink: "#17191c"          # primary text (15.9:1 on paper)
  ink-2: "#4d5157"        # secondary text (7.6:1 on paper)
  ink-3: "#6b6f75"        # timestamps, meta (4.9:1 on paper)
  line: "#dcd9d0"         # hairlines
  line-strong: "#b9b5aa"  # input borders (3.1:1)
  accent: "#1f6b4f"       # ledger green: primary action, links, focus
  accent-ink: "#ffffff"
  hold: "#8a5a00"         # awaiting approval (status only)
  success: "#2f6b3a"
  danger: "#a3322a"
dark:
  paper: "#141517"
  surface: "#1b1d20"
  sunken: "#222428"
  ink: "#e9e7e1"
  ink-2: "#b4b1a9"
  ink-3: "#8f8c85"
  line: "#2e3135"
  line-strong: "#4a4d52"
  accent: "#5fb08c"
  accent-ink: "#0f1a14"
  hold: "#d7a64a"
  success: "#79b886"
  danger: "#e07f76"
typography:
  family: "'IBM Plex Sans', system-ui, -apple-system, 'Segoe UI', sans-serif"
  mono: "'IBM Plex Mono', ui-monospace, Consolas, monospace"
  scale: [13, 14, 16, 18, 22, 28]
  body: { size: 16, line: 1.55 }
spacing: [4, 8, 12, 16, 24, 32, 48, 64]
rounded: { sm: 4, md: 6, lg: 8 }
motion: { in: 150ms, out: 120ms, ease: "cubic-bezier(.2,.8,.2,1)" }
---

## Overview
A console for operators who hand an instruction to the operations agent and need to see,
step by step, what it planned, what it ran, and what is waiting for them. Calm, exact,
auditable.

## Point of view
Reference: a dispatcher's run sheet / ship's log. Every execution is a sheet: a header with
the instruction and the numbers, then a ruled log of entries in time order with the node
name in a mono margin column, like a logbook's time column. Nothing is decorative; every
line on screen is a row the backend persisted.

Typographic decision: IBM Plex Sans for prose, IBM Plex Mono for the log margin, ids,
arguments and metrics. The mono carries the "machine record" voice; the sans carries the
human summary.

Layout decision: the plan sits in the right margin beside the log (as margin notes), not
above it, so you can read "intended" against "happened" side by side.

Signature element: the **hold slip**. When the run pauses for a human, a slip with a
dashed top edge (a tear-off line) is inserted into the log at the exact point it stopped,
listing the tool, risk and the exact arguments being approved, with the only filled
button on the screen: "Approve and continue".

## Colors
One accent (ledger green) for the primary action, links and focus. Amber `hold` only marks
"awaiting approval"; `danger` only failed/rejected; `success` only succeeded. Status always
also has a text label, never colour alone.

## Typography
| role | size | weight | notes |
|---|---|---|---|
| page title | 22 | 600 | -0.01em |
| section | 18 | 600 | |
| body | 16 | 400 | line 1.55 |
| label / meta | 14 | 500 | |
| log margin, ids | 13 mono | 400 | tabular |

## Layout
Max width 1280. Desktop: history rail 280 px | run sheet (log 1fr + plan margin 300 px).
Below 960 px the plan margin moves under the header; below 720 px the history rail becomes
a collapsible list above the sheet.

## Elevation
No shadows. Surfaces are separated by 1 px hairlines. The hold slip is distinguished by a
dashed top rule and the amber label, not by elevation.

## Components
- Button: primary (filled accent), secondary (hairline border), text. 40 px tall, radius 6.
  States: hover, focus-visible ring 2 px accent offset 2, active, disabled, busy (label
  changes to the action in progress).
- Status label: dot + sentence-case word, colour by status.
- Log row: mono time/node column (13 px), summary (16 px), optional details disclosure.
- Hold slip, run header, history item, empty/error notices.

## Copy
Plain and specific. Buttons: "Run instruction", "Approve and continue", "Reject action",
"Cancel run", "Save key". Errors say what happened and what to do next.

## Known gaps
No live push (the console polls every second while a run is active). No multi-user
presence. Dark mode follows the OS setting only.
