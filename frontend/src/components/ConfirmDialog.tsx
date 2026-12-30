import { type ReactNode, useId, useLayoutEffect, useRef } from "react";
import { IconX } from "./ui";

/**
 * Asks before an action that changes GitHub or can't easily be undone. Render it only while asking.
 *
 * A native modal `<dialog>`: the browser keeps focus inside, closes it on Escape, and gives focus
 * back to the button that opened it. Cancel is focused first, so a stray Enter changes nothing.
 * `error` keeps a failed attempt on screen, next to the button that retries it.
 */
export function ConfirmDialog({
  title,
  children,
  confirmLabel,
  busyLabel,
  busy,
  confirmDisabled = false,
  error,
  onConfirm,
  onCancel,
}: {
  title: string;
  children: ReactNode;
  confirmLabel: string;
  busyLabel: string;
  busy: boolean;
  /** Something in the dialog still has to be filled in. */
  confirmDisabled?: boolean;
  error: Error | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();

  // A layout effect, because focus only returns to the opener if the dialog is closed while it is
  // still in the page.
  useLayoutEffect(() => {
    const dialog = dialogRef.current!;
    dialog.showModal();
    cancelRef.current?.focus();
    return () => dialog.close();
  }, []);

  return (
    <dialog
      ref={dialogRef}
      className="confirm"
      aria-labelledby={titleId}
      onCancel={(e) => {
        e.preventDefault(); // React removes the dialog; the browser closing it too would desync them
        if (!busy) onCancel();
      }}
      onClose={() => {
        // Browsers close it after a few Escapes regardless. While the action runs, bring it back:
        // its result is shown here. Already open again means StrictMode reopened it (development).
        const dialog = dialogRef.current;
        if (!dialog || dialog.open) return;
        if (busy) dialog.showModal();
        else onCancel();
      }}
    >
      <h2 id={titleId}>{title}</h2>
      <div className="confirm-body">{children}</div>
      {error && (
        <div className="toast err" role="alert">
          <IconX /> {error.message}
        </div>
      )}
      <div className="confirm-actions">
        <button ref={cancelRef} className="btn" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button className="btn danger-solid" onClick={onConfirm} disabled={busy || confirmDisabled}>
          {busy ? busyLabel : confirmLabel}
        </button>
      </div>
    </dialog>
  );
}
