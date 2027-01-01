import { type FormEvent, type ReactNode, useEffect, useId } from "react";
import { createPortal } from "react-dom";
import { useBackLayer } from "../../backStack";

// Form dialog over whatever opened it (Settings, the top bar or a blank page).
export default function Dialog({
  title,
  onClose,
  onSubmit,
  busy = false,
  className,
  children,
}: {
  title: string;
  onClose: () => void;
  onSubmit: () => void;
  busy?: boolean;
  className?: string;
  children: ReactNode;
}) {
  const titleId = useId();
  useBackLayer(true, () => (busy ? false : onClose()));

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // Only this dialog closes, not the modal underneath.
      e.preventDefault();
      e.stopPropagation();
      if (!busy) onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [busy, onClose]);

  return createPortal(
    <div
      className="overlay cl-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      onClick={(e) => {
        // React bubbles portal events to the opener's backdrop.
        e.stopPropagation();
        if (!busy) onClose();
      }}
    >
      <form
        className={`modal cl-dialog${className ? ` ${className}` : ""}`}
        noValidate
        onClick={(e) => e.stopPropagation()}
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          onSubmit();
        }}
      >
        <h3 id={titleId}>{title}</h3>
        {children}
      </form>
    </div>,
    document.body,
  );
}
