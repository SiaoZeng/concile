/**
 * The one banner component (plan 5E): every banner of the UI (auth and status alerts, approval / input /
 * rewind / handover / recovery cards, the dissent notice, the patch truncation notice) is built here, so
 * structure, roles and the dismiss control are the same everywhere.
 *
 * Structure: `div.banner[.variant…]` > optional `div.banner-head` (`strong.banner-title` + plain detail) >
 * body nodes > optional `div.recovery-actions` > optional `button.banner-close`. All text is set as text
 * nodes; server and user text never pass through HTML parsing.
 *
 * Roles: `alert` (errors, announced at once), `group` (a card that waits for a decision, named by its
 * title), `status` (a notice that is announced politely), `note` (static, inside another component).
 */
import { mk } from './utils';

export type BannerRole = 'alert' | 'group' | 'status' | 'note';

export interface BannerOptions {
  role: BannerRole;
  /** Extra classes after `banner`, e.g. `error`, `interaction approval`, `recovery`. */
  variant?: string;
  /** Bold heading; names a `group` banner through `aria-labelledby`. */
  title?: string;
  /** Plain text after the heading, joined with `separator` (default ` · `). */
  detail?: string;
  separator?: string;
  /** Body nodes after the heading. */
  body?: Array<Node | string>;
  /** Controls, wrapped in `div.recovery-actions`. */
  actions?: Node[];
  dismiss?: { label: string; onDismiss: () => void };
}

let bannerSeq = 0;

export function banner(opts: BannerOptions): HTMLDivElement {
  const el = mk('div', opts.variant ? `banner ${opts.variant}` : 'banner');
  el.setAttribute('role', opts.role);
  if (opts.title !== undefined || opts.detail) {
    const head = mk('div', 'banner-head');
    if (opts.title !== undefined) {
      const title = mk('strong', 'banner-title', opts.title);
      title.id = `banner-title-${++bannerSeq}`;
      head.appendChild(title);
      if (opts.role === 'group') el.setAttribute('aria-labelledby', title.id);
    }
    if (opts.detail) head.append(`${opts.title !== undefined ? opts.separator ?? ' · ' : ''}${opts.detail}`);
    el.appendChild(head);
  }
  if (opts.body?.length) el.append(...opts.body);
  if (opts.actions?.length) {
    const row = mk('div', 'recovery-actions');
    row.append(...opts.actions);
    el.appendChild(row);
  }
  if (opts.dismiss) {
    const close = mk('button', 'banner-close', '×');
    close.setAttribute('aria-label', opts.dismiss.label);
    close.onclick = opts.dismiss.onDismiss;
    el.appendChild(close);
  }
  return el;
}
