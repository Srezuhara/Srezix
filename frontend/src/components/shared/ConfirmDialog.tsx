import { useState } from 'react';
import type { ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'framer-motion';
import { dialogIn, backdropIn } from '../../lib/motion';
import { useFocusTrap } from '../../hooks/useFocusTrap';
import './RebuildModal.css';
import './ConfirmDialog.css';

interface Props {
  isOpen:       boolean;
  title:        string;
  children:     ReactNode;
  confirmLabel: string;
  busyLabel:    string;
  cancelLabel:  string;
  /** Shown in the dialog, which stays open, when `onConfirm` rejects. */
  failure:      string;
  onConfirm:    () => Promise<void>;
  onCancel:     () => void;
}

/**
 * ConfirmDialog — asks before an action, in the centre of the screen.
 *
 * Rendered into <body>: a transformed ancestor would otherwise become the
 * frame `position: fixed` is measured from, and the dialog would sit in the
 * middle of a table instead of the window. Cancel comes first in the DOM, so
 * it takes the opening focus and a stray Enter does not confirm.
 *
 * When opened over another dialog, that dialog must switch its own focus trap
 * off, or one Escape closes both.
 */
export function ConfirmDialog(props: Props) {
  return createPortal(
    <AnimatePresence>
      {props.isOpen && <Dialog key="confirm" {...props} />}
    </AnimatePresence>,
    document.body,
  );
}

function Dialog({
  isOpen, title, children, confirmLabel, busyLabel, cancelLabel, failure,
  onConfirm, onCancel,
}: Props) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  const cancel = () => { if (!busy) onCancel(); };
  const dialogRef = useFocusTrap<HTMLDivElement>(isOpen, cancel);

  const confirm = async () => {
    setBusy(true);
    setFailed(false);
    try {
      await onConfirm();
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <motion.div
      className="modal-backdrop confirm-backdrop"
      onMouseDown={e => { if (e.target === e.currentTarget) cancel(); }}
      variants={backdropIn}
      initial="hidden"
      animate="visible"
      exit="exit"
    >
      <motion.div
        ref={dialogRef}
        className="panel rebuild confirm"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="confirm-title"
        aria-describedby="confirm-text"
        tabIndex={-1}
        variants={dialogIn}
        initial="hidden"
        animate="visible"
        exit="exit"
      >
        <header className="rebuild__head">
          <h2 id="confirm-title" className="rebuild__title">{title}</h2>
        </header>
        <div className="confirm__body">
          <p id="confirm-text">{children}</p>
          {failed && <p className="confirm__error" role="alert">{failure}</p>}
        </div>
        <footer className="rebuild__foot">
          <button type="button" className="btn btn-secondary" onClick={cancel} disabled={busy}>
            {cancelLabel}
          </button>
          <button type="button" className="btn confirm__go" onClick={() => void confirm()} disabled={busy}>
            {busy ? <><div className="spinner" /> {busyLabel}</> : confirmLabel}
          </button>
        </footer>
      </motion.div>
    </motion.div>
  );
}
