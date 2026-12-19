/**
 * Shared UI primitives — the only place component shapes are defined.
 *
 * Every color/font/size/radius resolves to theme.css tokens (mapped to
 * utilities in tailwind.css). The fixed design language:
 *   cards / panels       → rounded-xl (12px)
 *   modals               → rounded-2xl (16px)
 *   buttons / inputs     → rounded-lg (8px), FIXED heights
 *   chips / toggles      → rounded-md (6px)
 *   indicators / dots    → rounded-full
 *   disabled state       → disabled/disabled-fg tokens, never opacity hacks
 *   spacing              → 8pt grid (gap/p in 2/4/6/8 steps)
 */
import { X, Loader2 } from 'lucide-react';
import * as Dialog from '@radix-ui/react-dialog';

export function SectionLabel({ children, className = '' }) {
  return (
    <div className={`font-mono text-2xs tracking-[0.14em] uppercase text-text-muted ${className}`}>
      {children}
    </div>
  );
}

export function Card({ children, className = '', ...props }) {
  return (
    <div {...props} className={`bg-surface border border-border rounded-xl ${className}`}>
      {children}
    </div>
  );
}

const BUTTON_VARIANTS = {
  primary: 'bg-accent text-on-accent border-accent hover:bg-accent-hover hover:border-accent-hover',
  ghost: 'bg-transparent text-text-dim border-border-bright hover:text-text hover:bg-surface-2',
  danger: 'bg-transparent text-caution border-caution/40 hover:bg-caution-soft hover:border-caution',
  dangerSolid: 'bg-caution text-on-accent border-caution',
};

const BUTTON_SIZES = {
  sm: 'h-8 px-3',
  md: 'h-10 px-4',
};

export function Button({
  variant = 'primary',
  size = 'md',
  busy = false,
  icon: Icon,
  children,
  className = '',
  ...props
}) {
  return (
    <button
      {...props}
      className={`inline-flex items-center justify-center gap-2 rounded-lg border text-sm font-medium
        whitespace-nowrap transition-all active:scale-[0.97]
        disabled:bg-disabled disabled:text-disabled-fg disabled:border-transparent disabled:pointer-events-none
        ${BUTTON_SIZES[size]} ${BUTTON_VARIANTS[variant]} ${className}`}
    >
      {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : Icon && <Icon className="w-3.5 h-3.5" />}
      {children}
    </button>
  );
}

const ICON_BUTTON_SIZES = {
  sm: 'w-8 h-8',
  md: 'w-10 h-10',
};

export function IconButton({ icon: Icon, size = 'sm', danger = false, className = '', ...props }) {
  return (
    <button
      {...props}
      className={`inline-flex flex-shrink-0 items-center justify-center rounded-lg transition-colors
        disabled:bg-disabled disabled:text-disabled-fg disabled:pointer-events-none
        ${ICON_BUTTON_SIZES[size]} ${
          danger
            ? 'text-text-muted hover:text-caution hover:bg-caution-soft'
            : 'text-text-muted hover:text-text hover:bg-surface-2'
        } ${className}`}
    >
      <Icon className={size === 'md' ? 'w-4 h-4' : 'w-3.5 h-3.5'} />
    </button>
  );
}

/** Segmented toggle between a few options. options: [{ value, label }].
    `block` stretches it to the container width (tab-style). */
export function Segmented({ options, value, onChange, mono = false, block = false }) {
  return (
    <div className={`${block ? 'flex w-full' : 'inline-flex'} bg-panel border border-border rounded-lg p-1 gap-0.5`}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          onClick={() => onChange(o.value)}
          className={`h-6 px-2 rounded-md text-xs font-medium whitespace-nowrap transition-all ${
            block ? 'flex-1' : ''
          } ${mono ? 'font-mono uppercase' : ''} ${
            value === o.value
              ? 'bg-accent text-on-accent'
              : 'text-text-muted hover:text-text'
          }`}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

/** Chip — suggested questions, source citations, filters. */
export function Chip({ icon: Icon, active = false, mono = false, children, className = '', ...props }) {
  return (
    <button
      type="button"
      {...props}
      className={`inline-flex items-center gap-1.5 min-h-7 py-1 px-3 rounded-md border transition-all active:scale-[0.96]
        whitespace-normal text-left max-w-full
        ${mono ? 'font-mono text-xs' : 'text-sm'}
        ${
          active
            ? 'bg-accent-soft border-accent text-accent'
            : 'bg-surface border-border-bright text-text-dim hover:border-accent hover:text-accent hover:bg-accent-soft'
        } ${className}`}
    >
      {Icon && <Icon className="w-3 h-3 flex-shrink-0" />}
      {children}
    </button>
  );
}

/** Styled native checkbox (check glyph drawn in index.css `.checkbox`). */
export function Checkbox({ className = '', ...props }) {
  return <input type="checkbox" className={`checkbox ${className}`} {...props} />;
}

/** Shared text input / textarea classes (rounded-lg, fixed 40px height). */
export const inputCls =
  'h-10 w-full bg-carbon border border-border rounded-lg px-4 text-sm text-text ' +
  'placeholder:text-text-muted focus:outline-none focus:border-accent transition-colors ' +
  'disabled:bg-disabled disabled:text-disabled-fg';

/** Textarea variant — same language, flexible height. */
export const textareaCls =
  'w-full bg-carbon border border-border rounded-lg px-4 py-2 text-sm text-text ' +
  'placeholder:text-text-muted focus:outline-none focus:border-accent transition-colors resize-y';

/** Modal dialog: Radix handles focus trap, Esc, scroll lock and portal. */
export function Modal({ title, onClose, children, wide = false }) {
  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/50" />
        <Dialog.Content
          className={`fixed left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 z-50
            w-[calc(100%-48px)] ${wide ? 'max-w-[720px]' : 'max-w-[560px]'} max-h-[85vh] overflow-y-auto
            bg-surface border border-border-bright rounded-2xl shadow-2xl focus:outline-none`}
        >
          <div className="flex items-center justify-between pt-6 px-6">
            <Dialog.Title className="font-serif text-xl font-semibold text-text">{title}</Dialog.Title>
            <Dialog.Close asChild>
              <IconButton icon={X} title="Close" />
            </Dialog.Close>
          </div>
          <Dialog.Description className="sr-only">{title} dialog</Dialog.Description>
          <div className="p-6 space-y-4">{children}</div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** Settings-style operation row: title + description on the left, control on the right. */
export function OpRow({ title, sub, danger = false, children }) {
  return (
    <div
      className={`flex items-center justify-between gap-6 px-6 py-4 border rounded-xl transition-colors ${
        danger ? 'border-caution/30 bg-caution-soft' : 'border-border bg-panel hover:bg-surface-2'
      }`}
    >
      <span className="min-w-0">
        <h4 className={`text-sm font-semibold ${danger ? 'text-caution' : 'text-text'}`}>{title}</h4>
        <p className="text-xs text-text-dim mt-0.5">{sub}</p>
      </span>
      {children}
    </div>
  );
}
