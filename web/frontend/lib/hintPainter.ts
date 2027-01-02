/** Stroke, coordinate and mask helpers for painting a first-frame alpha hint. */

export type Point = [number, number];

export interface Stroke {
  erase: boolean;
  /** Brush diameter in clip pixels. */
  size: number;
  points: Point[];
}

/** One undoable step: a brush stroke, or wiping the whole mask. */
export type PaintOp = Stroke | "clear";

/** The server refuses bigger alpha hint images. */
export const MAX_HINT_PIXELS = 100_000_000;

/** Map a pointer position on the displayed canvas to clip pixels. */
export function toClipPoint(
  clientX: number,
  clientY: number,
  rect: { left: number; top: number; width: number; height: number },
  width: number,
  height: number,
): Point {
  return [
    ((clientX - rect.left) * width) / rect.width,
    ((clientY - rect.top) * height) / rect.height,
  ];
}

/** Brush diameter in clip pixels from a percentage of the longer side. */
export function brushDiameter(
  percent: number,
  width: number,
  height: number,
): number {
  return Math.max(1, Math.round((Math.max(width, height) * percent) / 100));
}

/** What to draw: the strokes since the last clear, and whether the loaded hint still shows. */
export function visibleOps(ops: PaintOp[]): {
  showBase: boolean;
  strokes: Stroke[];
} {
  const cleared = ops.lastIndexOf("clear");
  return {
    showBase: cleared < 0,
    strokes: ops.slice(cleared + 1) as Stroke[],
  };
}

export function drawStroke(ctx: CanvasRenderingContext2D, stroke: Stroke): void {
  const [first, ...rest] = stroke.points;
  if (!first) return;
  ctx.globalCompositeOperation = stroke.erase
    ? "destination-out"
    : "source-over";
  ctx.fillStyle = ctx.strokeStyle = "#ff2d55";
  ctx.lineWidth = stroke.size;
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.beginPath();
  // A pen reports pressure changes as moves that go nowhere, and a line of
  // zero length paints nothing.
  if (rest.every(([x, y]) => x === first[0] && y === first[1])) {
    ctx.arc(first[0], first[1], stroke.size / 2, 0, Math.PI * 2);
    ctx.fill();
    return;
  }
  ctx.moveTo(first[0], first[1]);
  for (const [x, y] of rest) ctx.lineTo(x, y);
  ctx.stroke();
}

/** Turn a grey matte (RGBA pixels) into the painter's form: the matte in alpha. */
export function greyToAlpha(data: Uint8ClampedArray): void {
  for (let i = 0; i < data.length; i += 4) {
    data[i + 3] = data[i];
    data[i] = 255;
    data[i + 1] = 45;
    data[i + 2] = 85;
  }
}

export function hasPaint(data: Uint8ClampedArray): boolean {
  for (let i = 3; i < data.length; i += 4) if (data[i] >= 128) return true;
  return false;
}

/** True when the frame is turned a quarter compared with the size the clip reports. */
export function isSideways(
  frameWidth: number,
  frameHeight: number,
  width: number,
  height: number,
): boolean {
  return width !== height && frameWidth > frameHeight !== width > height;
}

type Store = Pick<Storage, "getItem" | "setItem">;

const markKey = (clipName: string) => `ck-hint-frame:${clipName}`;

/** The server does not record which frame was painted, so this browser does. */
export function rememberMarkedFrame(
  store: Store,
  clipName: string,
  uploadedAt: number | null,
  frame: number,
): void {
  try {
    store.setItem(markKey(clipName), JSON.stringify({ uploadedAt, frame }));
  } catch {
    // Storage full or blocked: only the reminder is lost.
  }
}

/** The frame the current hint was painted on, or null if this browser doesn't know. */
export function markedFrame(
  store: Store,
  clipName: string,
  uploadedAt: number | null,
): number | null {
  try {
    const saved = JSON.parse(store.getItem(markKey(clipName)) ?? "null");
    return saved?.uploadedAt === uploadedAt && typeof saved?.frame === "number"
      ? saved.frame
      : null;
  } catch {
    return null;
  }
}
