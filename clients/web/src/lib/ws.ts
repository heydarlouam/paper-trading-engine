/**
 * The event stream.
 *
 * The backend reconnects to *its* upstream with exponential backoff and full jitter,
 * for a reason it documents: an outage disconnects every client at once, and undelayed
 * retries synchronise them into a thundering herd against a server that is already
 * struggling. The same argument applies one layer out, to browsers reconnecting to
 * this API, so the same policy is implemented here.
 *
 * The retry counter resets on a received *frame* rather than on a successful open. A
 * socket that connects and immediately dies is not a working connection, and treating
 * it as one turns backoff into a tight loop at exactly the moment backoff exists for.
 */

import type { StreamEvent } from "./types";

export type StreamStatus = "idle" | "connecting" | "open" | "reconnecting" | "failed";

const BASE_DELAY_MS = 500;
const MAX_DELAY_MS = 15_000;
const MAX_ATTEMPTS = 10;

interface Handlers {
  onEvent: (event: StreamEvent) => void;
  onStatus: (status: StreamStatus, detail?: string) => void;
}

export class EventStream {
  private socket: WebSocket | null = null;
  private timer: number | null = null;
  private attempt = 0;
  private closed = false;

  constructor(
    private readonly token: string,
    private readonly handlers: Handlers,
  ) {}

  start(): void {
    this.closed = false;
    this.open();
  }

  stop(): void {
    this.closed = true;
    if (this.timer !== null) window.clearTimeout(this.timer);
    this.timer = null;
    this.socket?.close();
    this.socket = null;
    this.handlers.onStatus("idle");
  }

  private url(): string {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    // The token travels as a query parameter because a browser cannot set headers on a
    // WebSocket handshake. The backend documents the cost of that (query strings reach
    // server logs and browser history in a way an Authorization header does not) and
    // accepts it for a short-lived access token.
    return `${scheme}://${window.location.host}/ws?token=${encodeURIComponent(this.token)}`;
  }

  private open(): void {
    this.handlers.onStatus(this.attempt === 0 ? "connecting" : "reconnecting");

    let socket: WebSocket;
    try {
      socket = new WebSocket(this.url());
    } catch (error) {
      this.scheduleRetry(String(error));
      return;
    }
    this.socket = socket;

    socket.onmessage = (message) => {
      // Reset on a frame, not on open: see the module note.
      this.attempt = 0;
      try {
        const parsed = JSON.parse(message.data as string) as StreamEvent | { type: string };
        if ("event_type" in parsed) this.handlers.onEvent(parsed);
        else this.handlers.onStatus("open");
      } catch {
        // A frame this build cannot read is not a reason to drop the connection; the
        // next one is probably fine, and the alternative is a reconnect loop driven by
        // one malformed message.
      }
    };

    socket.onopen = () => this.handlers.onStatus("open");
    socket.onerror = () => {
      /* onclose always follows, and carries the useful information. */
    };
    socket.onclose = (event) => {
      this.socket = null;
      if (this.closed) return;
      this.scheduleRetry(event.reason || `closed with code ${event.code}`);
    };
  }

  private scheduleRetry(reason: string): void {
    if (this.attempt >= MAX_ATTEMPTS) {
      this.handlers.onStatus("failed", reason);
      return;
    }
    // Full jitter: the delay is drawn uniformly from [0, backoff] rather than being
    // backoff exactly, so clients that dropped together do not return together.
    const ceiling = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** this.attempt);
    const delay = Math.random() * ceiling;
    this.attempt += 1;
    this.handlers.onStatus("reconnecting", reason);
    this.timer = window.setTimeout(() => this.open(), delay);
  }
}
