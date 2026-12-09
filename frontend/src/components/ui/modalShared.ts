import { type RefObject, useEffect, useRef } from 'react';

// Shared panel chrome; the overlay/container adds positioning and sizing.
export const PANEL_CLASS = 'bg-bg-card rounded-xl border border-border shadow-lg max-h-[90vh] overflow-y-auto p-6';

const FOCUSABLE_SELECTOR = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

// Modals can stack (e.g. a confirm dialog on top of the deploy modal); only
// the top-most one reacts to Escape. Audit 2026-10-22 FE-1: the old stack
// was dead code (never pushed, id always 0). Top-most is now derived from
// DOM order: all overlays share the same z-index, so whichever overlay comes
// later in the document — or is nested inside one that does — renders on
// top, and Escape must reach only that one. DOM order (not mount-effect
// order) is what decides this, and mount effects run child-first, so a
// naive push/pop stack would get nested modals backwards.
const mountedModals = new Set<HTMLElement>();

/**
 * Escape + Tab-trap keyboard handling for a modal overlay element. The
 * overlay is both the focus-trap scope and the element registered in the
 * mountedModals stack (so Escape only reaches the top-most overlay).
 */
export function useModalKeys<T extends HTMLElement>(overlay: RefObject<T | null>, onEscape: () => void) {
  const onEscapeRef = useRef(onEscape);
  onEscapeRef.current = onEscape;

  useEffect(() => {
    const el = overlay.current;
    if (!el) return;
    mountedModals.add(el);
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        // Another overlay later in document order (or nested after this
        // one) renders on top — Escape belongs to it, not to this modal.
        const covered = [...mountedModals].some(
          (other) => other !== el
            && (el.compareDocumentPosition(other) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0,
        );
        if (covered) return;
        e.stopPropagation();
        onEscapeRef.current();
        return;
      }
      if (e.key !== 'Tab') return;
      const focusables = Array.from(el.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
        .filter((f) => !f.hasAttribute('disabled'));
      if (focusables.length === 0) { e.preventDefault(); return; }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey && (active === first || active === el)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => {
      document.removeEventListener('keydown', onKeyDown, true);
      mountedModals.delete(el);
    };
  }, [overlay]);
}

/**
 * Moves initial focus to the first [data-modal-close] inside `rootRef` and
 * restores the previously focused element when it unmounts.
 */
export function useModalFocus<T extends HTMLElement>(rootRef: RefObject<T | null>) {
  useEffect(() => {
    const previouslyFocused = document.activeElement as HTMLElement | null;
    rootRef.current?.querySelector<HTMLElement>('[data-modal-close]')?.focus();
    return () => { previouslyFocused?.focus(); };
    // Keyed on the ref IDENTITY: callers that swap which panel is "first"
    // (e.g. ServerConfigDeployDock passes the config panel's ref while it
    // is open, the deploy panel's ref afterwards) re-run this effect on the
    // swap, moving focus to the newly visible panel's close button. The
    // cleanup briefly restores the old target before the new run refocuses,
    // so the net effect is a synchronous hand-off.
  }, [rootRef]);
}
