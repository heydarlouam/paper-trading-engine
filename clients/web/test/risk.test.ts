import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { marginRatio } from "../src/lib/format.ts";

describe("CFD margin level display", () => {
  it("shows an em dash when there is no used margin", () => {
    assert.equal(marginRatio(null), "—");
    assert.equal(marginRatio(undefined), "—");
  });

  it("shows the margin level as a percentage", () => {
    assert.equal(marginRatio(0), "0.00%");
    assert.equal(marginRatio(12500), "125.00%");
  });
});
