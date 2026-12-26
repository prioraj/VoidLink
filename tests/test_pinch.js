/* Unit test verifying midpoint-anchored pinch-to-zoom math in web/controller.js */
const assert = require("assert");
const { computePinchTransform, containedRect } = require("../web/controller.js");

const state = {
  startDist: 100,
  startMidX: 300,
  startMidY: 200,
  startScale: 1.0,
  startTx: 0,
  startTy: 0,
};

// Zoom in 2x while keeping fingers centered at (300, 200).
// The point under the midpoint MUST stay at (300, 200), NOT drift to the left edge!
const res = computePinchTransform(state, 200, 300, 200);
assert.strictEqual(res.scale, 2.0);
assert.strictEqual(res.tx, -300);
assert.strictEqual(res.ty, -200);

// Screen position of anchor (300, 200) after transform: tx + anchor * scale
const screenX = res.tx + 300 * res.scale;
const screenY = res.ty + 200 * res.scale;
assert.strictEqual(screenX, 300);
assert.strictEqual(screenY, 200);

// Verify object-fit: contain box math for portrait desktop inside vertical phone
const fitVert = containedRect(360, 740, 720, 1280);
assert.strictEqual(Math.round(fitVert.width), 360);
assert.strictEqual(Math.round(fitVert.height), 640);
assert.strictEqual(Math.round(fitVert.top), 50);
assert.strictEqual(Math.round(fitVert.left), 0);

// Verify landscape desktop inside vertical phone (never squished!)
const fitLandInVert = containedRect(360, 740, 1280, 720);
assert.strictEqual(Math.round(fitLandInVert.width), 360);
assert.strictEqual(Math.round(fitLandInVert.height), 203);
assert.strictEqual(Math.round(fitLandInVert.top), 269);

console.log("PASS: midpoint-anchored pinch-to-zoom & object-fit:contain math verified.");
