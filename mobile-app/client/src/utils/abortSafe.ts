/**
 * Hermes / React Native has no global DOMException.
 * `new DOMException(...)` and `e instanceof DOMException` throw
 * "Property 'DOMException' doesn't exist" and crash the app via ErrorBoundary.
 */

export class AbortThrownError extends Error {
  override name = 'AbortError';

  constructor(message = 'Aborted') {
    super(message);
  }
}

/** Throw-safe abort error for RN (never touches DOMException). */
export function abortedError(message = 'Aborted'): Error {
  return new AbortThrownError(message);
}

/** Detect abort from fetch / AbortController / our queues — DOMException-free. */
export function isAbortError(e: unknown): boolean {
  if (e == null || typeof e !== 'object') return false;
  const name = (e as { name?: unknown }).name;
  if (name === 'AbortError') return true;
  if (e instanceof Error && /abort/i.test(e.message)) return true;
  return false;
}
