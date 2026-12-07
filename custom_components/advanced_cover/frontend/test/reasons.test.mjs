import assert from "node:assert/strict";
import { test } from "node:test";

import { formatReason, reasonSeverity } from "../src/reasons.ts";
import { fakeHass } from "./fake-hass.mjs";

const failed = "service call failed: Failed to send request: device did not respond";
const reached =
  "device did not confirm the command, but the cover reached the target: " +
  "Failed to send request: device did not respond";

test("a failed service call is an error", () => {
  assert.equal(
    formatReason(fakeHass(), failed),
    "Home Assistant service call failed: Failed to send request: device did not respond"
  );
  assert.equal(reasonSeverity(failed), "error");
});

test("an unacknowledged move that arrived is info, not an error", () => {
  assert.equal(
    formatReason(fakeHass(), reached),
    "The device did not confirm the command, but the cover reached its target " +
      "(Failed to send request: device did not respond)."
  );
  assert.equal(reasonSeverity(reached), "info");
});
