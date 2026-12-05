import { describe, expect, it, vi } from "vitest";

import { ReadingTracker, type ReadingReport, type TrackerDeps } from "./reading-tracker";

function harness(visible = true): {
  tracker: ReadingTracker;
  clock: { t: number };
  sent: ReadingReport[];
  timers: Map<number, () => void>;
  tick: () => void;
  deps: TrackerDeps;
  state: { visible: boolean; inFrame: boolean; fail: boolean };
} {
  const clock = { t: 0 };
  const sent: ReadingReport[] = [];
  const timers = new Map<number, () => void>();
  let nextId = 1;
  let interval: () => void = () => undefined;
  const state = { visible, inFrame: false, fail: false };
  const deps: TrackerDeps = {
    now: () => clock.t,
    send: async (report) => {
      if (state.fail) {
        throw new Error("offline");
      }
      sent.push(report);
    },
    isVisible: () => state.visible,
    focusInFrame: () => state.inFrame,
    setTimeout: (callback) => {
      const id = nextId++;
      timers.set(id, callback);
      return id;
    },
    clearTimeout: (handle) => timers.delete(handle as number),
    setInterval: (callback) => {
      interval = callback;
      return 0;
    },
    clearInterval: vi.fn(),
  };
  const tracker = new ReadingTracker(deps, {
    flushMs: 30_000,
    idleMs: 120_000,
    frameIdleMs: 600_000,
  });
  return { tracker, clock, sent, timers, tick: () => interval(), deps, state };
}

function fireTimers(timers: Map<number, () => void>): void {
  for (const [id, callback] of [...timers]) {
    timers.delete(id);
    callback();
  }
}

describe("ReadingTracker", () => {
  it("debounces position reports and carries the reading time", async () => {
    const { tracker, clock, sent, timers } = harness();
    clock.t = 4_000;
    tracker.setPosition(3, 10);
    clock.t = 5_000;
    tracker.setPosition(4, 10);
    expect(timers.size).toBe(1);
    fireTimers(timers);
    await Promise.resolve();
    expect(sent).toEqual([{ position: 4, total: 10, seconds: 5 }]);
  });

  it("stops counting after the idle limit", async () => {
    const { tracker, clock, sent, tick } = harness();
    clock.t = 300_000; // five minutes without any activity
    tick();
    await Promise.resolve();
    expect(tracker.running).toBe(false);
    expect(sent).toEqual([{ position: 1, total: 0, seconds: 120 }]);
  });

  it("allows a longer idle time while the chapter frame has the focus", () => {
    const { tracker, clock, tick, state } = harness();
    state.inFrame = true;
    clock.t = 300_000;
    tick();
    expect(tracker.running).toBe(true);
  });

  it("does not count while the tab is hidden", async () => {
    const { tracker, clock, sent, state } = harness();
    clock.t = 10_000;
    state.visible = false;
    tracker.visibilityChanged();
    await Promise.resolve();
    expect(sent).toEqual([{ position: 1, total: 0, seconds: 10 }]);
    clock.t = 70_000;
    tracker.activity();
    expect(tracker.running).toBe(false);
    state.visible = true;
    tracker.visibilityChanged();
    clock.t = 75_000;
    expect(tracker.pendingSeconds).toBe(5);
  });

  it("does not start in a hidden tab", () => {
    const { tracker } = harness(false);
    expect(tracker.running).toBe(false);
  });

  it("reports on close and then stays stopped", async () => {
    const { tracker, clock, sent } = harness();
    tracker.setPosition(2, 5);
    clock.t = 42_500;
    await tracker.close();
    expect(sent).toEqual([{ position: 2, total: 5, seconds: 42 }]);
    tracker.activity();
    expect(tracker.running).toBe(false);
  });

  it("keeps time and position when a report fails", async () => {
    const { tracker, clock, sent, state } = harness();
    tracker.setPosition(2, 5);
    clock.t = 20_000;
    state.fail = true;
    await tracker.flush();
    state.fail = false;
    clock.t = 30_000;
    await tracker.flush();
    expect(sent).toEqual([{ position: 2, total: 5, seconds: 30 }]);
  });

  it("flushes periodically while reading", async () => {
    const { clock, sent, tick } = harness();
    clock.t = 31_000;
    tick();
    await Promise.resolve();
    expect(sent).toEqual([{ position: 1, total: 0, seconds: 31 }]);
  });
});
