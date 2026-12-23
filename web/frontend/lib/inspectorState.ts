export const INSPECTOR_STATE_COOKIE = "ck_inspector_state";
export const INSPECTOR_STATE_VERSION = 1;
export const INSPECTOR_COOKIE_MAX_AGE_SECONDS = 604800; // 7 days
export const MAX_INSPECTOR_COOKIE_BYTES = 512;

export const VALID_INSPECTOR_SECTIONS = [
  "presets",
  "time",
  "frames",
  "hint",
  "despill",
  "linear",
  "output",
] as const;

export type InspectorSectionId = (typeof VALID_INSPECTOR_SECTIONS)[number];

export interface InspectorCookieState {
  openSections?: string[];
  presetId?: string | null;
}

interface RawInspectorCookiePayload {
  v: typeof INSPECTOR_STATE_VERSION;
  s?: string[];
  p?: string;
}

const VALID_SECTION_SET = new Set<string>(VALID_INSPECTOR_SECTIONS);
const PRESET_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
const encoder = new TextEncoder();

function utf8ByteLength(value: string): number {
  return encoder.encode(value).byteLength;
}

function sanitizeSections(sections: unknown[]): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const item of sections) {
    if (
      typeof item === "string" &&
      VALID_SECTION_SET.has(item) &&
      !seen.has(item)
    ) {
      seen.add(item);
      result.push(item);
    }
  }
  return result;
}

function isValidPresetId(value: unknown): value is string {
  return typeof value === "string" && PRESET_ID_RE.test(value);
}

/** Extract the raw value of a single named cookie from a Cookie header string. */
export function extractCookieValue(
  cookieHeader: string,
  name: string,
): string | undefined {
  if (!cookieHeader) return undefined;
  const parts = cookieHeader.split(";");
  for (const part of parts) {
    const trimmed = part.trimStart();
    const eq = trimmed.indexOf("=");
    if (eq === -1) continue;
    if (trimmed.slice(0, eq) === name) {
      return trimmed.slice(eq + 1);
    }
  }
  return undefined;
}

function parseV1Payload(
  raw: string | undefined | null,
): InspectorCookieState | null {
  if (!raw || utf8ByteLength(raw) > MAX_INSPECTOR_COOKIE_BYTES) {
    return null;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(decodeURIComponent(raw));
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return null;
  }
  const obj = parsed as Record<string, unknown>;
  if (obj.v !== INSPECTOR_STATE_VERSION) {
    return null;
  }

  const state: InspectorCookieState = {};
  if (Array.isArray(obj.s)) {
    state.openSections = sanitizeSections(obj.s);
  }
  if (isValidPresetId(obj.p)) {
    state.presetId = obj.p;
  }
  return state;
}

/** Parse and validate a raw `ck_inspector_state` cookie value. */
export function parseInspectorStateCookie(
  raw: string | undefined | null,
): InspectorCookieState {
  return parseV1Payload(raw) ?? {};
}

/** Serialize inspector state to a URL-encoded compact JSON cookie value. */
export function serializeInspectorStateCookie(
  state: InspectorCookieState,
): string {
  const payload: RawInspectorCookiePayload = { v: INSPECTOR_STATE_VERSION };
  if (state.openSections !== undefined) {
    payload.s = sanitizeSections(state.openSections);
  }
  if (isValidPresetId(state.presetId)) {
    payload.p = state.presetId;
  }
  return encodeURIComponent(JSON.stringify(payload));
}

/** Format the full `document.cookie` assignment string for the inspector cookie. */
export function buildInspectorCookieHeader(
  value: string,
  isHttps: boolean,
): string {
  const secure = isHttps ? "; Secure" : "";
  return `${INSPECTOR_STATE_COOKIE}=${value}; Path=/; Max-Age=${INSPECTOR_COOKIE_MAX_AGE_SECONDS}; SameSite=Lax${secure}`;
}

/** Read the current inspector state from `document.cookie` (safe during SSR). */
export function readInspectorState(): InspectorCookieState {
  if (typeof document === "undefined") return {};
  try {
    const raw = extractCookieValue(document.cookie, INSPECTOR_STATE_COOKIE);
    return parseInspectorStateCookie(raw);
  } catch {
    return {};
  }
}

/**
 * Re-write an existing valid `ck_inspector_state` cookie unchanged to restart
 * its 7-day Max-Age window. No-op when absent or invalid.
 */
export function refreshInspectorStateCookie(): boolean {
  if (typeof document === "undefined") return false;
  try {
    const raw = extractCookieValue(document.cookie, INSPECTOR_STATE_COOKIE);
    const parsed = parseV1Payload(raw);
    if (parsed === null) return false;
    const encoded = serializeInspectorStateCookie(parsed);
    if (utf8ByteLength(encoded) > MAX_INSPECTOR_COOKIE_BYTES) return false;
    const isHttps =
      typeof window !== "undefined" && window.location.protocol === "https:";
    document.cookie = buildInspectorCookieHeader(encoded, isHttps);
    return true;
  } catch {
    return false;
  }
}

/** Merge a partial update into `ck_inspector_state` without clobbering sibling keys. */
export function updateInspectorState(
  patch: Partial<InspectorCookieState>,
): void {
  if (typeof document === "undefined") return;
  try {
    const current = readInspectorState();
    const next: InspectorCookieState = {
      openSections:
        patch.openSections !== undefined
          ? patch.openSections
          : current.openSections,
      presetId:
        patch.presetId !== undefined ? patch.presetId : current.presetId,
    };
    const encoded = serializeInspectorStateCookie(next);
    if (utf8ByteLength(encoded) > MAX_INSPECTOR_COOKIE_BYTES) return;
    const isHttps =
      typeof window !== "undefined" && window.location.protocol === "https:";
    document.cookie = buildInspectorCookieHeader(encoded, isHttps);
  } catch {
    /* ignore blocked cookie writes */
  }
}
