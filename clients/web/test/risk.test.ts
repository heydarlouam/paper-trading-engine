import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { DEMO_INTRADAY_LABEL, DEMO_INTRADAY_NOTE, regimeLabel } from "../src/lib/risk.ts";
import { marginRatio } from "../src/lib/format.ts";

describe("demo labelling", () => {
  it("names the figure as a demo and says it is not FINRA compliance", () => {
    assert.equal(DEMO_INTRADAY_LABEL, "Demo Intraday Buying Power");
    assert.match(DEMO_INTRADAY_NOTE, /Not the FINRA Rule 4210 intraday margin test/);
    assert.match(DEMO_INTRADAY_NOTE, /overnight buying power/);
  });

  it("never presents the intraday regime as compliance", () => {
    assert.match(regimeLabel("intraday_margin"), /not FINRA 4210/);
    assert.doesNotMatch(regimeLabel("intraday_margin"), /compliant|complies/i);
  });

  it("labels the legacy rule as legacy", () => {
    assert.equal(regimeLabel("legacy_pdt"), "legacy pattern-day-trader rule");
  });
});

describe("margin ratio display", () => {
  it("shows an em dash for null, and a percentage for a number", () => {
    assert.equal(marginRatio(null), "—");
    assert.equal(marginRatio(undefined), "—");
    assert.equal(marginRatio(0), "0.00%");
    assert.equal(marginRatio(12500), "125.00%");
  });
});
