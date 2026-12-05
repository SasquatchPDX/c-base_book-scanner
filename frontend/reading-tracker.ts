/**
 * Reading position and reading time for the book-page reader (#260).
 *
 * The clock runs only while the reader panel is open, the tab is visible and the
 * member is active: a position change, scrolling, a key or a pointer in the panel
 * keeps it going, and after `idleMs` without any of them it stops. While the
 * focus is inside the sandboxed chapter frame the parent page cannot see scrolling
 * there, so a longer `frameIdleMs` applies instead.
 *
 * Reports are debounced after a position change, sent at least every `flushMs`
 * while the clock runs, and sent when the panel closes or the tab is hidden. Each
 * carries the whole seconds read since the previous one.
 */

export interface ReadingReport {
  position: number;
  total: number;
  seconds: number;
}

export interface TrackerDeps {
  now: () => number;
  send: (report: ReadingReport) => Promise<void>;
  isVisible: () => boolean;
  focusInFrame: () => boolean;
  setTimeout: (callback: () => void, ms: number) => unknown;
  clearTimeout: (handle: unknown) => void;
  setInterval: (callback: () => void, ms: number) => unknown;
  clearInterval: (handle: unknown) => void;
}

export interface TrackerOptions {
  debounceMs: number;
  flushMs: number;
  idleMs: number;
  frameIdleMs: number;
  tickMs: number;
}

export const DEFAULT_TRACKER_OPTIONS: TrackerOptions = {
  debounceMs: 1500,
  flushMs: 30_000,
  idleMs: 120_000,
  frameIdleMs: 600_000,
  tickMs: 5_000,
};

export class ReadingTracker {
  position = 1;
  total = 0;
  private readonly deps: TrackerDeps;
  private readonly options: TrackerOptions;
  private open = true;
  private runningSince: number | null = null;
  private lastActivity: number;
  private lastFlush: number;
  private accumulatedMs = 0;
  private dirty = false;
  private debounce: unknown = null;
  private readonly ticker: unknown;

  constructor(deps: TrackerDeps, options: Partial<TrackerOptions> = {}) {
    this.deps = deps;
    this.options = { ...DEFAULT_TRACKER_OPTIONS, ...options };
    this.lastActivity = deps.now();
    this.lastFlush = this.lastActivity;
    this.ticker = deps.setInterval(() => this.tick(), this.options.tickMs);
    this.activity();
  }

  /** Whole seconds counted so far and not yet reported (for tests and the UI). */
  get pendingSeconds(): number {
    return Math.floor(this.currentMs() / 1000);
  }

  get running(): boolean {
    return this.runningSince !== null;
  }

  /** The member moved to another page, chapter or image. */
  setPosition(position: number, total: number): void {
    const changed = position !== this.position || total !== this.total;
    this.position = Math.max(1, Math.floor(position));
    this.total = Math.max(0, Math.floor(total));
    this.activity();
    if (changed) {
      this.dirty = true;
      this.scheduleReport();
    }
  }

  /** Scrolling, a key or a pointer in the reader. */
  activity(): void {
    this.lastActivity = this.deps.now();
    if (this.open && this.deps.isVisible() && this.runningSince === null) {
      this.runningSince = this.lastActivity;
    }
  }

  /** The tab became hidden or visible again. */
  visibilityChanged(): void {
    if (this.deps.isVisible()) {
      this.activity();
    } else {
      this.stopClock(this.deps.now());
      void this.flush();
    }
  }

  /** The panel closed, or another file was chosen: stop and report. */
  async close(): Promise<void> {
    this.open = false;
    this.deps.clearInterval(this.ticker);
    if (this.debounce !== null) {
      this.deps.clearTimeout(this.debounce);
      this.debounce = null;
    }
    this.stopClock(this.deps.now());
    await this.flush();
  }

  /** Report the position and the whole seconds read since the last report. */
  async flush(): Promise<void> {
    const now = this.deps.now();
    if (this.runningSince !== null) {
      this.accumulatedMs += now - this.runningSince;
      this.runningSince = now;
    }
    const seconds = Math.floor(this.accumulatedMs / 1000);
    if (!this.dirty && seconds === 0) {
      return;
    }
    this.accumulatedMs -= seconds * 1000;
    this.dirty = false;
    this.lastFlush = now;
    try {
      await this.deps.send({
        position: this.position,
        total: this.total,
        seconds,
      });
    } catch {
      // Keep the time for the next report; the position is sent again then too.
      this.accumulatedMs += seconds * 1000;
      this.dirty = true;
    }
  }

  private tick(): void {
    const now = this.deps.now();
    const idleLimit = this.deps.focusInFrame() ? this.options.frameIdleMs : this.options.idleMs;
    if (this.runningSince !== null && now - this.lastActivity >= idleLimit) {
      this.stopClock(this.lastActivity + idleLimit);
    }
    if (now - this.lastFlush >= this.options.flushMs) {
      void this.flush();
    }
  }

  private stopClock(at: number): void {
    if (this.runningSince !== null) {
      this.accumulatedMs += Math.max(at - this.runningSince, 0);
      this.runningSince = null;
    }
  }

  private currentMs(): number {
    return (
      this.accumulatedMs + (this.runningSince !== null ? this.deps.now() - this.runningSince : 0)
    );
  }

  private scheduleReport(): void {
    if (this.debounce !== null) {
      this.deps.clearTimeout(this.debounce);
    }
    this.debounce = this.deps.setTimeout(() => {
      this.debounce = null;
      void this.flush();
    }, this.options.debounceMs);
  }
}

export type ObserveVisible = (
  items: HTMLElement[],
  root: HTMLElement,
  onChange: (index: number) => void,
) => () => void;

/**
 * Call `onChange` with the index of the first item visible in `root` whenever it
 * changes (the page, image or text page the member is at). Returns a disposer.
 */
export const observeFirstVisible: ObserveVisible = (items, root, onChange) => {
  if (typeof IntersectionObserver === "undefined" || items.length === 0) {
    return () => undefined;
  }
  const visible = new Set<number>();
  let reported = -1;
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const index = items.indexOf(entry.target as HTMLElement);
        if (index < 0) {
          continue;
        }
        if (entry.isIntersecting) {
          visible.add(index);
        } else {
          visible.delete(index);
        }
      }
      if (visible.size === 0) {
        return;
      }
      const first = Math.min(...visible);
      if (first !== reported) {
        reported = first;
        onChange(first);
      }
    },
    { root, threshold: 0 },
  );
  for (const item of items) {
    observer.observe(item);
  }
  return () => observer.disconnect();
};

/** Scroll an item to the top of the reader, where supported (not in jsdom). */
export function scrollToItem(item: HTMLElement | undefined): void {
  item?.scrollIntoView?.({ block: "start" });
}
