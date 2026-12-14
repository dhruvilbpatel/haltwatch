/**
 * Run a task at once, then at most once per window for each key; while a window is
 * open the latest task for that key waits and runs when it closes. Keys don't wait
 * for each other.
 */
export function createTrailingThrottle(delayMs: number) {
  interface Slot {
    last: number;
    timer: ReturnType<typeof setTimeout> | undefined;
    pending: (() => void) | undefined;
  }
  const slots = new Map<string, Slot>();

  return {
    run(key: string, task: () => void) {
      let slot = slots.get(key);
      if (!slot) {
        slot = { last: Number.NEGATIVE_INFINITY, timer: undefined, pending: undefined };
        slots.set(key, slot);
      }
      const current = slot;
      current.pending = task;
      if (current.timer !== undefined) return;
      const fire = () => {
        current.last = Date.now();
        current.timer = undefined;
        const next = current.pending;
        current.pending = undefined;
        next?.();
      };
      const wait = current.last + delayMs - Date.now();
      if (wait <= 0) fire();
      else current.timer = setTimeout(fire, wait);
    },
    cancel() {
      for (const slot of slots.values()) {
        clearTimeout(slot.timer);
        slot.timer = undefined;
        slot.pending = undefined;
      }
    },
  };
}
