import type { CSSProperties } from "react";

const EDGE = 8; // smallest gap between a popover and the window's edge
const GAP = 6; // between a popover and its button

/**
 * Where to put a fixed-position popover so that it stays on screen, whatever ends up inside it.
 *
 * It opens below the button, or above when that side has less than `roomy` pixels and there is more
 * space above. Opening upwards sets `bottom`, so the popover grows away from the button. The height
 * is capped at the space on that side, and `.fix-pop` scrolls past it: a diff preview arrives after
 * the popover has opened and can be any length.
 */
export function placePopover(button: DOMRect, width: number, roomy = 320): CSSProperties {
  const left = Math.max(EDGE, Math.min(button.right - width, window.innerWidth - width - EDGE));
  const below = window.innerHeight - button.bottom - GAP - EDGE;
  const above = button.top - GAP - EDGE;
  return below < roomy && above > below
    ? { left, bottom: window.innerHeight - button.top + GAP, maxHeight: above }
    : { left, top: button.bottom + GAP, maxHeight: below };
}
