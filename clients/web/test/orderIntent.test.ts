import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { IntentBook, fingerprintOrder, outcomeIsUnknown } from "../src/lib/orderIntent.ts";

const order = { account_id: "a", symbol: "BTCUSD", side: "BUY", quantity: "0.1" };
let minted = 0;
const mint = () => `key-${++minted}`;
const networkError = new TypeError("Failed to fetch");
const refusal = Object.assign(new Error("insufficient"), { status: 422 });
const serverError = Object.assign(new Error("boom"), { status: 503 });

describe("fingerprintOrder", () => {
  it("ignores key order and undefined fields", () => {
    const a = fingerprintOrder({ ...order, limit_price: undefined });
    const b = fingerprintOrder({ quantity: "0.1", side: "BUY", symbol: "BTCUSD", account_id: "a" });
    assert.equal(a, b);
  });

  it("changes when any real field changes", () => {
    assert.notEqual(fingerprintOrder(order), fingerprintOrder({ ...order, quantity: "0.2" }));
  });
});

describe("outcomeIsUnknown", () => {
  it("treats a network failure as unknown", () => assert.equal(outcomeIsUnknown(networkError), true));
  it("treats a 5xx as unknown", () => assert.equal(outcomeIsUnknown(serverError), true));
  it("treats projection-pending 503 as unknown", () =>
    assert.equal(outcomeIsUnknown(Object.assign(new Error("pending"), { status: 503 })), true));
  it("treats a genuine 409 conflict as a definite refusal", () =>
    assert.equal(outcomeIsUnknown(Object.assign(new Error("key conflict"), { status: 409 })), false));
  it("treats a 4xx as a definite refusal", () => assert.equal(outcomeIsUnknown(refusal), false));
});

describe("IntentBook: retry keeps the key, a new order gets a new one", () => {
  it("reuses the key after a network failure (retry after timeout)", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    const first = book.keyFor(fp, mint);
    book.settle(fp, networkError);
    const retry = book.keyFor(fp, mint);
    assert.equal(retry, first);
  });

  it("reuses the key after a 5xx", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    const first = book.keyFor(fp, mint);
    book.settle(fp, serverError);
    assert.equal(book.keyFor(fp, mint), first);
  });

  it("keeps the same key for projection-pending and clears it only after replay succeeds", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    const pending = Object.assign(new Error("projection pending"), { status: 503 });
    const first = book.keyFor(fp, mint);
    book.settle(fp, pending);
    assert.equal(book.keyFor(fp, mint), first);
    book.settle(fp);
    assert.notEqual(book.keyFor(fp, mint), first);
  });

  it("mints a new key after a success, so an identical later order is a new order", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    const first = book.keyFor(fp, mint);
    book.settle(fp);
    const second = book.keyFor(fp, mint);
    assert.notEqual(second, first);
  });

  it("mints a new key after a definite refusal, because a refusal records nothing", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    const first = book.keyFor(fp, mint);
    book.settle(fp, refusal);
    assert.notEqual(book.keyFor(fp, mint), first);
  });

  it("keeps an earlier unresolved key when the form was changed and changed back", () => {
    const book = new IntentBook();
    const fpA = fingerprintOrder(order);
    const fpB = fingerprintOrder({ ...order, quantity: "0.2" });
    const keyA = book.keyFor(fpA, mint);
    book.settle(fpA, networkError);
    const keyB = book.keyFor(fpB, mint);
    book.settle(fpB);
    assert.notEqual(keyB, keyA);
    assert.equal(book.keyFor(fpA, mint), keyA, "A may have executed; its key must survive");
  });

  it("never reuses a key across different fingerprints", () => {
    const book = new IntentBook();
    const keyA = book.keyFor(fingerprintOrder(order), mint);
    const keyB = book.keyFor(fingerprintOrder({ ...order, side: "SELL" }), mint);
    assert.notEqual(keyA, keyB);
  });

  it("holds nothing after everything settles", () => {
    const book = new IntentBook();
    const fp = fingerprintOrder(order);
    book.keyFor(fp, mint);
    book.settle(fp, networkError);
    assert.equal(book.size, 1);
    book.keyFor(fp, mint);
    book.settle(fp);
    assert.equal(book.size, 0);
  });
});


class MemoryStorage {
  private values = new Map<string, string>();
  getItem(key: string): string | null { return this.values.get(key) ?? null; }
  setItem(key: string, value: string): void { this.values.set(key, value); }
  removeItem(key: string): void { this.values.delete(key); }
}

describe("IntentBook session persistence", () => {
  it("restores an unresolved key after the page-level book is recreated", () => {
    const storage = new MemoryStorage();
    const fp = fingerprintOrder(order);
    const firstBook = new IntentBook(storage);
    const firstKey = firstBook.keyFor(fp, mint);
    firstBook.settle(fp, serverError);

    const afterReload = new IntentBook(storage);
    assert.equal(afterReload.keyFor(fp, mint), firstKey);
  });

  it("removes a settled key from session storage", () => {
    const storage = new MemoryStorage();
    const fp = fingerprintOrder(order);
    const book = new IntentBook(storage);
    book.keyFor(fp, mint);
    book.settle(fp);
    assert.equal(new IntentBook(storage).size, 0);
  });
});
