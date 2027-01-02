import assert from "node:assert/strict";
import test from "node:test";
import { dockSide, placeCard, spotlightRect } from "../lib/tourPlacement.ts";
import { pendingSteps, TOUR_STEPS } from "../lib/tourSteps.ts";

const view = { width: 1440, height: 900 };
const card = { width: 360, height: 190 };
const inside = (p, c = card, v = view) =>
  p.left >= 12 && p.top >= 12 && p.left + c.width <= v.width - 12 && p.top + c.height <= v.height - 12;
const overlaps = (p, s) =>
  p.left < s.left + s.width && p.left + card.width > s.left && p.top < s.top + s.height && p.top + card.height > s.top;

test("the spotlight pads its target and stays on screen", () => {
  assert.deepEqual(spotlightRect({ left: 100, top: 100, width: 50, height: 20 }, view), { left: 94, top: 94, width: 62, height: 32 });
  const tall = spotlightRect({ left: 900, top: -200, width: 600, height: 3000 }, view);
  assert.deepEqual([tall.top, tall.height, tall.left + tall.width], [4, 892, 1436]);
});

test("the card uses the preferred side when it fits", () => {
  const spot = { left: 10, top: 300, width: 220, height: 40 };
  assert.deepEqual(placeCard(spot, card, view, "right"), { left: 244, top: 225 });
});

test("the card never covers the target or leaves the screen when a side is free", () => {
  for (const left of [4, 500, 1200])
    for (const top of [4, 400, 850])
      for (const side of ["left", "right", "top", "bottom"]) {
        const spot = { left, top, width: 200, height: 40 };
        const at = placeCard(spot, card, view, side);
        assert.ok(inside(at), `${left},${top},${side}`);
        assert.ok(!overlaps(at, spot), `${left},${top},${side}`);
      }
});

test("a target that fills the screen gets the card inside it", () => {
  const spot = spotlightRect({ left: 0, top: 0, width: 1440, height: 900 }, view);
  const at = placeCard(spot, card, view, "right");
  assert.ok(inside(at) && at.left > 900 && at.top > 600);
});

test("on phones the card docks away from the target", () => {
  const phone = { width: 390, height: 844 };
  const size = { width: 366, height: 190 };
  assert.equal(dockSide({ left: 0, top: 60, width: 390, height: 60 }, size, phone), "bottom");
  assert.equal(dockSide({ left: 0, top: 740, width: 390, height: 60 }, size, phone), "top");
});

test("steps are limited to the page, unseen and available", () => {
  const all = () => true;
  const ids = (path, seen = [], ok = all) => pendingSteps(path, new Set(seen), ok).map((s) => s.id);
  assert.equal(ids("/clips")[0], "clips-upload");
  assert.ok(!ids("/clips").includes("clip-viewer"));
  assert.ok(ids("/clips/demo").includes("clip-viewer"));
  assert.ok(!ids("/clips/demo").includes("clips-upload"));
  assert.ok(!ids("/nodes/setup").includes("nodes-overview"));
  assert.ok(!ids("/jobs", ["jobs-sections"]).includes("jobs-sections"));
  assert.deepEqual(ids("/jobs", [], (s) => s.includes("jobs-sections")), ["jobs-sections"]);
  assert.ok(ids("/profile").includes("nav-menu"));
  assert.ok(!ids("/profile", ["nav-clips"]).includes("nav-menu"));
  assert.equal(new Set(TOUR_STEPS.map((s) => s.id)).size, TOUR_STEPS.length);
});
