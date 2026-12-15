import { AsyncLocalStorage } from "node:async_hooks";

const captures = new AsyncLocalStorage<{ turnId: string; step: number }>();

export function withTurnCapture<T>(turnId: string, fn: () => T): T {
  return captures.run({ turnId, step: 0 }, fn);
}

export function nextCaptureStep() {
  const context = captures.getStore();
  if (!context) return null;
  return { turnId: context.turnId, step: ++context.step };
}
