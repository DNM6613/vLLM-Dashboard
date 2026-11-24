import { type ReactNode, useRef } from 'react';
import { X } from 'lucide-react';
import { useI18n } from '../../i18n/context';
import { PANEL_CLASS, useModalFocus, useModalKeys } from './modalShared';

interface ModalProps {
  title: string;
  icon?: ReactNode;
  maxWidth?: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  /** Optional action rendered on the title row, left of the close button. */
  headerAction?: ReactNode;
  /** Hide the scroll indicator (the panel stays scrollable). */
  hideScrollbar?: boolean;
  /**
   * Set to false for a modal opened on top of another modal (the deploy
   * modal from the server config modal): the overlay still catches outside
   * clicks, but the dark backdrop/blur is skipped so the parent modal's
   * backdrop is the only dimming layer.
   */
  backdrop?: boolean;
}

interface ModalHeaderProps {
  icon?: ReactNode;
  title: string;
  onClose: () => void;
  /** Action rendered left of the close button (e.g. the deploy button). */
  action?: ReactNode;
}

export function ModalHeader({ icon, title, onClose, action }: ModalHeaderProps) {
  const { t } = useI18n();
  return (
    <div className="flex items-center justify-between mb-4">
      <h3 className="font-medium flex items-center gap-2 text-base">{icon}{title}</h3>
      <div className="flex items-center gap-2">
        {action}
        <button
          data-modal-close
          onClick={onClose}
          aria-label={t('Close')}
          className="p-1 rounded-lg hover:bg-bg-hover transition-colors text-text-muted"
        >
          <X className="w-5 h-5" />
        </button>
      </div>
    </div>
  );
}

export function Modal({ title, icon, maxWidth = 'max-w-xl', onClose, children, footer, headerAction, hideScrollbar, backdrop = true }: ModalProps) {
  const overlayRef = useRef<HTMLDivElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);

  useModalKeys(overlayRef, onClose);
  useModalFocus(panelRef);

  return (
    <div
      ref={overlayRef}
      // No outside-click close (user ruling 2026-11-03: clicking outside
      // must not close any panel); the overlay still blocks the modal
      // underneath so its inputs are not clickable while this one is open.
      className={`fixed inset-0 z-[95] flex items-center justify-center p-4${backdrop ? ' bg-black/60 backdrop-blur-sm' : ''}`}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        className={`${PANEL_CLASS} w-full ${maxWidth}${hideScrollbar ? ' no-scrollbar' : ''}`}
      >
        <ModalHeader icon={icon} title={title} onClose={onClose} action={headerAction} />
        {children}
        {footer && <div className="flex justify-end mt-4 gap-2">{footer}</div>}
      </div>
    </div>
  );
}
