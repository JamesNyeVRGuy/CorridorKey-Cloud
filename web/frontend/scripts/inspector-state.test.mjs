import assert from "node:assert/strict";
import test from "node:test";
import {
  INSPECTOR_COOKIE_MAX_AGE_SECONDS,
  INSPECTOR_STATE_COOKIE,
  MAX_INSPECTOR_COOKIE_BYTES,
  VALID_INSPECTOR_SECTIONS,
  buildInspectorCookieHeader,
  extractCookieValue,
  parseInspectorStateCookie,
  refreshInspectorStateCookie,
  serializeInspectorStateCookie,
} from "../lib/inspectorState.ts";

test("round-trips valid open sections and preset ID", () => {
  const input = {
    openSections: ["presets", "time", "output"],
    presetId: "org-a1b2c3d4e5f6",
  };
  const encoded = serializeInspectorStateCookie(input);
  assert.ok(encoded.length <= MAX_INSPECTOR_COOKIE_BYTES);
  assert.deepEqual(parseInspectorStateCookie(encoded), input);
});

test("preserves explicit empty sections array", () => {
  const encoded = serializeInspectorStateCookie({ openSections: [] });
  assert.deepEqual(parseInspectorStateCookie(encoded), { openSections: [] });
});

test("omits preset ID when null, empty, or invalid", () => {
  for (const presetId of [null, undefined, "", "bad id", "org/123", "a".repeat(65)]) {
    const encoded = serializeInspectorStateCookie({
      openSections: ["time"],
      presetId,
    });
    const decoded = JSON.parse(decodeURIComponent(encoded));
    assert.equal("p" in decoded, false);
    assert.deepEqual(parseInspectorStateCookie(encoded), {
      openSections: ["time"],
    });
  }
});

test("filters unknown section names and deduplicates", () => {
  const raw = encodeURIComponent(
    JSON.stringify({
      v: 1,
      s: ["time", "unknown", "time", 42, "linear", ...VALID_INSPECTOR_SECTIONS],
    }),
  );
  assert.deepEqual(parseInspectorStateCookie(raw), {
    openSections: [
      "time",
      "linear",
      "presets",
      "frames",
      "hint",
      "despill",
      "output",
    ],
  });
});

test("rejects invalid preset IDs in parsed cookie", () => {
  for (const badId of ["", "a b", "../x", "org;foo=bar", "a".repeat(65), 123]) {
    const raw = encodeURIComponent(
      JSON.stringify({ v: 1, s: ["time"], p: badId }),
    );
    assert.deepEqual(parseInspectorStateCookie(raw), {
      openSections: ["time"],
    });
  }
});

test("rejects wrong schema version, non-objects, malformed JSON, and bad encoding", () => {
  const badValues = [
    undefined,
    null,
    "",
    "not-json",
    "%E0%A4%A",
    encodeURIComponent("[]"),
    encodeURIComponent('"str"'),
    encodeURIComponent("null"),
    encodeURIComponent(JSON.stringify({ s: ["time"] })),
    encodeURIComponent(JSON.stringify({ v: 2, s: ["time"] })),
    encodeURIComponent(JSON.stringify({ v: "1", s: ["time"] })),
  ];
  for (const raw of badValues) {
    assert.deepEqual(parseInspectorStateCookie(raw), {});
  }
});

test("rejects oversized cookie values over 512 bytes", () => {
  const oversized = "a".repeat(MAX_INSPECTOR_COOKIE_BYTES + 1);
  assert.deepEqual(parseInspectorStateCookie(oversized), {});

  const paddedJson = encodeURIComponent(
    JSON.stringify({ v: 1, s: ["time"], extra: "x".repeat(600) }),
  );
  assert.ok(paddedJson.length > MAX_INSPECTOR_COOKIE_BYTES);
  assert.deepEqual(parseInspectorStateCookie(paddedJson), {});
});

test("extractCookieValue reads the named cookie cleanly", () => {
  const header = `other=1; ${INSPECTOR_STATE_COOKIE}=%7B%22v%22%3A1%7D; another=2`;
  assert.equal(
    extractCookieValue(header, INSPECTOR_STATE_COOKIE),
    "%7B%22v%22%3A1%7D",
  );
  assert.equal(extractCookieValue(header, "missing"), undefined);
  assert.equal(extractCookieValue("", INSPECTOR_STATE_COOKIE), undefined);
  assert.equal(
    extractCookieValue(`${INSPECTOR_STATE_COOKIE}_extra=1`, INSPECTOR_STATE_COOKIE),
    undefined,
  );
});

test("buildInspectorCookieHeader sets expected attributes and Secure only on HTTPS", () => {
  assert.equal(INSPECTOR_COOKIE_MAX_AGE_SECONDS, 604800);
  const value = serializeInspectorStateCookie({ openSections: ["output"] });
  const httpHeader = buildInspectorCookieHeader(value, false);
  assert.equal(
    httpHeader,
    `${INSPECTOR_STATE_COOKIE}=${value}; Path=/; Max-Age=604800; SameSite=Lax`,
  );
  assert.equal(/HttpOnly/i.test(httpHeader), false);
  assert.equal(/Secure/i.test(httpHeader), false);

  const httpsHeader = buildInspectorCookieHeader(value, true);
  assert.equal(
    httpsHeader,
    `${INSPECTOR_STATE_COOKIE}=${value}; Path=/; Max-Age=604800; SameSite=Lax; Secure`,
  );
  assert.equal(/HttpOnly/i.test(httpsHeader), false);
});

test("refreshInspectorStateCookie rewrites valid cookies unchanged with 7-day Max-Age", () => {
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const writes = [];
  let currentCookie = "";

  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      get cookie() {
        return currentCookie;
      },
      set cookie(v) {
        writes.push(v);
        currentCookie = v.split(";")[0];
      },
    },
  });
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { location: { protocol: "http:" } },
  });

  try {
    // Missing cookie -> no write
    currentCookie = "";
    assert.equal(refreshInspectorStateCookie(), false);
    assert.equal(writes.length, 0);

    // Invalid cookies -> no write
    for (const bad of [
      "not-json",
      encodeURIComponent(JSON.stringify({ v: 2, s: ["time"] })),
      encodeURIComponent(JSON.stringify({ v: 1, pad: "x".repeat(600) })),
    ]) {
      currentCookie = `${INSPECTOR_STATE_COOKIE}=${bad}`;
      assert.equal(refreshInspectorStateCookie(), false);
    }
    assert.equal(writes.length, 0);

    // Valid cookie with preset only -> rewritten unchanged without adding s
    const presetOnly = encodeURIComponent(
      JSON.stringify({ v: 1, p: "org-a1b2c3d4e5f6" }),
    );
    currentCookie = `${INSPECTOR_STATE_COOKIE}=${presetOnly}`;
    assert.equal(refreshInspectorStateCookie(), true);
    assert.equal(writes.length, 1);
    assert.equal(
      writes[0],
      `${INSPECTOR_STATE_COOKIE}=${presetOnly}; Path=/; Max-Age=604800; SameSite=Lax`,
    );

    // Valid cookie with sections and preset -> rewritten unchanged with HTTPS Secure
    globalThis.window.location.protocol = "https:";
    const both = serializeInspectorStateCookie({
      openSections: ["presets", "output"],
      presetId: "org-a1b2c3d4e5f6",
    });
    currentCookie = `${INSPECTOR_STATE_COOKIE}=${both}`;
    assert.equal(refreshInspectorStateCookie(), true);
    assert.equal(writes.length, 2);
    assert.equal(
      writes[1],
      `${INSPECTOR_STATE_COOKIE}=${both}; Path=/; Max-Age=604800; SameSite=Lax; Secure`,
    );
  } finally {
    if (prevDoc === undefined) delete globalThis.document;
    else Object.defineProperty(globalThis, "document", { configurable: true, value: prevDoc });
    if (prevWin === undefined) delete globalThis.window;
    else Object.defineProperty(globalThis, "window", { configurable: true, value: prevWin });
  }
});
