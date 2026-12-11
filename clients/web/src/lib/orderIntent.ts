/**
 * Keeps one Idempotency-Key per unresolved order intent, so a retry reuses it.
 *
 * The rule, in short:
 *   - A new key is minted only for a fingerprint with no unresolved attempt.
 *   - A success clears the fingerprint, so the next identical order is a new order.
 *   - A definitive refusal clears it because the server confirms no order was accepted.
 *   - A network failure or 5xx leaves it in place, because the server may have acted.
 *   - An HTTP 503 projection-pending response is retryable and also leaves it in place.
 *
 * The book is keyed by fingerprint rather than holding one key, so changing the form and
 * then changing it back still reuses the key of the attempt that may have executed.
 */

export function fingerprintOrder(order: Record<string, unknown>): string {
  const entries = Object.keys(order)
    .sort()
    .filter((key) => order[key] !== undefined)
    .map((key) => [key, order[key]]);
  return JSON.stringify(entries);
}

/** Whether the outcome of a failed attempt is unknown. Duck-typed to avoid importing the client. */
export function outcomeIsUnknown(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  if (typeof status === "number") return status >= 500;
  return true;
}

export interface IntentStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

const STORAGE_KEY = "tengine.order-intents.v1";

function browserSessionStorage(): IntentStorage | undefined {
  try {
    return typeof window === "undefined" ? undefined : window.sessionStorage;
  } catch {
    // Storage can be unavailable in privacy-restricted or sandboxed contexts.
    return undefined;
  }
}

export class IntentBook {
  private readonly pending = new Map<string, string>();

  private readonly storage: IntentStorage | undefined;

  constructor(storage: IntentStorage | undefined = browserSessionStorage()) {
    this.storage = storage;
    try {
      const raw = storage?.getItem(STORAGE_KEY);
      if (!raw) return;
      const parsed: unknown = JSON.parse(raw);
      if (!Array.isArray(parsed)) return;
      for (const entry of parsed) {
        if (
          Array.isArray(entry) &&
          entry.length === 2 &&
          typeof entry[0] === "string" &&
          typeof entry[1] === "string"
        ) {
          this.pending.set(entry[0], entry[1]);
        }
      }
    } catch {
      // A malformed or inaccessible cache must never prevent order entry.
      this.pending.clear();
    }
  }

  private persist(): void {
    try {
      if (!this.storage) return;
      if (this.pending.size === 0) this.storage.removeItem(STORAGE_KEY);
      else this.storage.setItem(STORAGE_KEY, JSON.stringify([...this.pending.entries()]));
    } catch {
      // The in-memory book remains authoritative for this mounted page.
    }
  }

  keyFor(fingerprint: string, mintKey: () => string): string {
    const existing = this.pending.get(fingerprint);
    if (existing !== undefined) return existing;
    const fresh = mintKey();
    this.pending.set(fingerprint, fresh);
    this.persist();
    return fresh;
  }

  /** Call once per attempt. Pass the error if the attempt failed. */
  settle(fingerprint: string, error?: unknown): void {
    if (error === undefined || !outcomeIsUnknown(error)) {
      this.pending.delete(fingerprint);
      this.persist();
    }
  }

  get size(): number {
    return this.pending.size;
  }
}
