/**
 * Minimal typed store (plan 5E, P2-13): one state object, written only through `set`, read through the
 * `Readonly` `state` and observed through selector subscriptions. No framework, no dependencies (layer 0).
 *
 * - `set(patch)` assigns the changed top-level keys (identity comparison) and notifies once.
 * - `batch(fn)` defers notification until the outermost batch ends (one render per snapshot).
 * - `subscribe(select, listener, equals)` runs `listener(next, prev)` only when the selected value changed
 *   under `equals` (default `Object.is`; `shallowEqual` for tuples of slices); a throwing listener is reported
 *   and does not stop the others.
 *
 * The state object itself is stable (consumers may keep `store.state` in a constant); `Readonly<T>` makes
 * every direct top-level assignment a type error, so all writes go through `set` and reach the subscribers.
 */

export type Equality<R> = (a: R, b: R) => boolean;

/** `Object.is`, or element-wise `Object.is` for arrays of equal length (selector tuples). */
export function shallowEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  return a.every((v, i) => Object.is(v, b[i]));
}

/** Reports a listener's error as uncaught (`reportError`: console + window `error` event), else to the console. */
function reportListenerError(err: unknown): void {
  if (typeof globalThis.reportError === 'function') globalThis.reportError(err);
  else console.error('[concile] store listener failed', err);
}

interface Subscription<T> {
  select: (s: Readonly<T>) => unknown;
  listener: (next: unknown, prev: unknown) => void;
  equals: Equality<unknown>;
  last: unknown;
}

export class Store<T extends object> {
  readonly state: Readonly<T>;
  private readonly subs = new Set<Subscription<T>>();
  private depth = 0;
  private dirty = false;
  private flushing = false;

  constructor(initial: T) {
    this.state = initial;
  }

  set(patch: Partial<T>): void {
    const target = this.state as T;
    for (const key of Object.keys(patch) as Array<keyof T>) {
      const value = patch[key] as T[keyof T];
      if (Object.is(target[key], value)) continue;
      target[key] = value;
      this.dirty = true;
    }
    if (this.dirty && this.depth === 0) this.flush();
  }

  batch(fn: () => void): void {
    this.depth += 1;
    try {
      fn();
    } finally {
      this.depth -= 1;
      if (this.depth === 0 && this.dirty) this.flush();
    }
  }

  select<R>(selector: (s: Readonly<T>) => R): R {
    return selector(this.state);
  }

  subscribe<R>(
    select: (s: Readonly<T>) => R,
    listener: (next: R, prev: R) => void,
    equals: Equality<R> = Object.is,
  ): () => void {
    const sub: Subscription<T> = {
      select,
      listener: listener as (next: unknown, prev: unknown) => void,
      equals: equals as Equality<unknown>,
      last: select(this.state),
    };
    this.subs.add(sub);
    return () => {
      this.subs.delete(sub);
    };
  }

  /**
   * Notifies every subscriber whose selection changed; a `set` from a listener triggers one more pass. Listeners
   * are isolated: a throwing one is reported (`reportListenerError`) and the others still run.
   */
  private flush(): void {
    if (this.flushing) return;
    this.flushing = true;
    try {
      while (this.dirty) {
        this.dirty = false;
        for (const sub of Array.from(this.subs)) {
          if (!this.subs.has(sub)) continue;
          const next = sub.select(this.state);
          if (sub.equals(next, sub.last)) continue;
          const prev = sub.last;
          sub.last = next;
          try {
            sub.listener(next, prev);
          } catch (err) {
            // One failing listener must not starve the others nor abort the caller's render after `set`
            // (snapshot application). It is reported like an uncaught error (console, `error` event), never hidden.
            reportListenerError(err);
          }
        }
      }
    } finally {
      this.flushing = false;
    }
  }
}
