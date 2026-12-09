import { useEffect, useRef, useState } from "react";
import { useI18n } from "../i18n";
import Icon from "./ui/Icon";
import { IconButton } from "./ui/Button";

const DEBOUNCE_MS = 250;

/**
 * Debounced search input shared by Library and History. Keeps its own local
 * text state for snappy typing and only emits the (trimmed-ish) query upstream
 * after a short pause, so each page can fire a backend request per settled term.
 *
 * The input is uncontrolled: React never writes its value during a render.
 * A controlled input loses keystrokes when a render commits inside the
 * `input` event, between the browser inserting the text and React's change
 * check (it runs after the capture listeners and their microtasks, where a
 * pending update of the page flushes synchronously): the commit puts the old
 * value back, React sees no change and never calls onChange. A page that
 * re-renders while it loads (History right after its tab opens) hit that.
 * Only a reset from outside (clear filters) writes the DOM value.
 */
export default function SearchBox({
  value,
  onChange,
  placeholder,
  autoFocus,
}: {
  value: string;
  onChange: (q: string) => void;
  placeholder?: string;
  autoFocus?: boolean;
}) {
  const { t } = useI18n();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const initial = useRef(value);
  // Mirrors the input for the clear button and Escape.
  const [text, setText] = useState(value);
  const timer = useRef<number | undefined>(undefined);
  // The last value sent upstream: it comes back as `value` and is not a reset.
  const emitted = useRef(value);

  const write = (next: string) => {
    if (inputRef.current && inputRef.current.value !== next) inputRef.current.value = next;
    setText(next);
  };

  // A reset from outside (e.g. clear filters). Our own debounced emit coming
  // back must not overwrite what was typed since.
  useEffect(() => {
    if (value === emitted.current) return;
    emitted.current = value;
    window.clearTimeout(timer.current);
    write(value);
  }, [value]);

  const emit = (next: string) => {
    setText(next);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      emitted.current = next;
      onChange(next);
    }, DEBOUNCE_MS);
  };

  const clear = () => {
    window.clearTimeout(timer.current);
    write("");
    emitted.current = "";
    onChange("");
  };

  useEffect(() => () => window.clearTimeout(timer.current), []);

  return (
    <div className="searchbox">
      <Icon name="search" size="sm" className="searchbox-icon" />
      <input
        ref={inputRef}
        defaultValue={initial.current}
        autoFocus={autoFocus}
        placeholder={placeholder}
        onChange={(e) => emit(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape" && text) {
            e.preventDefault();
            clear();
          }
        }}
      />
      {text && (
        <IconButton
          className="searchbox-clear"
          icon="close"
          label={t("clear_search")}
          onClick={clear}
        />
      )}
    </div>
  );
}
