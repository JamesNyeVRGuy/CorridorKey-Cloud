"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { PointerEvent } from "react";
import { createPortal } from "react-dom";
import { Brush, Eraser, Trash2, Undo2 } from "lucide-react";
import ConfirmDialog from "@/components/ConfirmDialog";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import type { AlphaHintInfo, Clip } from "@/lib/api";
import {
  brushDiameter,
  drawStroke,
  greyToAlpha,
  hasPaint,
  isSideways,
  MAX_HINT_PIXELS,
  toClipPoint,
  visibleOps,
} from "@/lib/hintPainter";
import type { PaintOp, Stroke } from "@/lib/hintPainter";

/** Paint a rough matte over the first processed frame and save it as the hint. */
export default function AlphaHintPainter({
  clip,
  width,
  height,
  frame,
  paintedOn,
  onClose,
  onSaved,
}: {
  clip: Clip;
  width: number;
  height: number;
  /** The first processed frame, which a single-image hint applies to. */
  frame: number;
  /** Frame the current hint was painted on, when known. */
  paintedOn: number | null;
  onClose: () => void;
  onSaved: (info: AlphaHintInfo) => Promise<void>;
}) {
  const hint = clip.alpha_hint;
  const loadsHint =
    hint.present &&
    hint.kind === "image" &&
    hint.width === width &&
    hint.height === height;

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const baseRef = useRef<HTMLCanvasElement | null>(null);
  const strokeRef = useRef<{ pointer: number; stroke: Stroke } | null>(null);
  const savingRef = useRef(false);
  const [ops, setOps] = useState<PaintOp[]>([]);
  const [erase, setErase] = useState(false);
  const [percent, setPercent] = useState(6);
  const [base, setBase] = useState<"loading" | "ready" | "failed" | "none">(
    loadsHint ? "loading" : "none",
  );
  const [frameProblem, setFrameProblem] = useState<string | null>(
    width * height > MAX_HINT_PIXELS
      ? "This clip is too large to paint on."
      : null,
  );
  const [frameLoaded, setFrameLoaded] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);

  // Load the current single-image hint as the starting mask. The preview may be
  // on another origin, so it needs CORS or the canvas can't be read back.
  const hintUrl = loadsHint
    ? api.alphaHints.previewUrl(clip.name, 0, hint.uploaded_at)
    : null;
  useEffect(() => {
    if (!hintUrl) return;
    const image = new Image();
    image.crossOrigin = "use-credentials";
    image.onload = () => {
      try {
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext("2d")!;
        ctx.drawImage(image, 0, 0);
        const pixels = ctx.getImageData(0, 0, width, height);
        greyToAlpha(pixels.data);
        ctx.putImageData(pixels, 0, 0);
        baseRef.current = canvas;
        setBase("ready");
      } catch {
        setBase("failed");
      }
    };
    image.onerror = () => setBase("failed");
    image.src = hintUrl;
    return () => {
      image.onload = image.onerror = null;
    };
  }, [hintUrl, width, height]);

  // Undo replays the strokes; image snapshots would be far too big for 4K.
  useEffect(() => {
    const ctx = canvasRef.current?.getContext("2d");
    if (!ctx) return;
    const { showBase, strokes } = visibleOps(ops);
    ctx.globalCompositeOperation = "source-over";
    ctx.clearRect(0, 0, width, height);
    if (showBase && baseRef.current) ctx.drawImage(baseRef.current, 0, 0);
    for (const stroke of strokes) drawStroke(ctx, stroke);
  }, [ops, base, width, height]);

  const dirty = ops.length > 0;
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  // Back is a client-side navigation, which beforeunload never sees. While
  // there are strokes, an extra history entry catches it. The entry is a copy
  // of the current one, so the router's state stays intact.
  const guardRef = useRef<string | null>(null);
  const returningRef = useRef(false);
  const latestRef = useRef({ dirty, onClose });
  useEffect(() => {
    latestRef.current = { dirty, onClose };
    if (!dirty || guardRef.current) return;
    window.history.pushState({ ...window.history.state }, "");
    guardRef.current = window.location.href;
  }, [dirty, onClose]);
  // Subscribe once: the router re-renders during popstate, and a listener that
  // is replaced then misses that very event.
  useEffect(() => {
    function back() {
      if (returningRef.current) {
        returningRef.current = false;
        return;
      }
      const here = window.location.href === guardRef.current;
      if (here && latestRef.current.dirty) {
        if (!savingRef.current) setConfirmDiscard(true);
        // Step forward again: pushing a new entry without a click could be skipped.
        returningRef.current = true;
        window.history.forward();
      } else if (guardRef.current) {
        guardRef.current = null;
        if (here) latestRef.current.onClose();
      }
    }
    window.addEventListener("popstate", back);
    return () => window.removeEventListener("popstate", back);
  }, []);
  // Saving, closing and discarding all unmount: take the extra entry back out.
  useEffect(
    () => () => {
      if (window.location.href === guardRef.current) window.history.back();
    },
    [],
  );

  const ready = frameLoaded && !frameProblem && base !== "loading";

  const pointAt = useCallback(
    (e: PointerEvent<HTMLCanvasElement>) =>
      toClipPoint(
        e.clientX,
        e.clientY,
        e.currentTarget.getBoundingClientRect(),
        width,
        height,
      ),
    [width, height],
  );

  function startStroke(e: PointerEvent<HTMLCanvasElement>) {
    if (!ready || savingRef.current || strokeRef.current || e.button !== 0)
      return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    const stroke = {
      erase,
      size: brushDiameter(percent, width, height),
      points: [pointAt(e)],
    };
    strokeRef.current = { pointer: e.pointerId, stroke };
    drawStroke(e.currentTarget.getContext("2d")!, stroke);
  }

  function moveStroke(e: PointerEvent<HTMLCanvasElement>) {
    const active = strokeRef.current;
    if (active?.pointer !== e.pointerId) return;
    const { points } = active.stroke;
    points.push(pointAt(e));
    drawStroke(e.currentTarget.getContext("2d")!, {
      ...active.stroke,
      points: points.slice(-2),
    });
  }

  function endStroke(e: PointerEvent<HTMLCanvasElement>) {
    const active = strokeRef.current;
    if (active?.pointer !== e.pointerId) return;
    strokeRef.current = null;
    setOps((all) => [...all, active.stroke]);
  }

  /** Throwing keeps the dialog, and the drawing, open with the message. */
  async function save() {
    const canvas = canvasRef.current!;
    savingRef.current = true;
    try {
      const pixels = canvas.getContext("2d")!.getImageData(0, 0, width, height);
      if (!hasPaint(pixels.data))
        throw new Error("Nothing is painted yet. Paint over your subject.");
      // Transparent is background: the server reads the matte from alpha.
      const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, "image/png"),
      );
      if (!blob)
        throw new Error("This browser could not make an image this large.");
      await onSaved(
        await api.upload.alphaHint(
          clip.name,
          new File([blob], "alpha-hint.png", { type: "image/png" }),
        ),
      );
    } finally {
      savingRef.current = false;
    }
  }

  return createPortal(
    <>
      <ConfirmDialog
        wide
        title={`Mark subject on frame ${frame}`}
        confirmLabel="Use as hint"
        cancelLabel="Close"
        confirmDisabled={!ready || (!dirty && base !== "ready")}
        onCancel={() => (dirty ? setConfirmDiscard(true) : onClose())}
        onConfirm={save}
        body={
          <div className="grid gap-2">
            <p>
              Paint over the person or thing you want to keep. A rough shape is
              enough.
            </p>
            {base === "ready" && paintedOn != null && paintedOn !== frame && (
              <p role="status" className="text-xs text-amber-400">
                This hint was painted on frame {paintedOn}. Saving uses it on
                frame {frame}, so check that it still fits.
              </p>
            )}
            {base === "failed" && (
              <p role="alert" className="text-xs text-destructive">
                Your current hint could not be loaded. Saving will replace it.
              </p>
            )}
            {frameProblem && (
              <p role="alert" className="text-xs text-destructive">
                {frameProblem}
              </p>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant={erase ? "outline" : "default"}
                aria-pressed={!erase}
                onClick={() => setErase(false)}
              >
                <Brush aria-hidden="true" />
                Add
              </Button>
              <Button
                type="button"
                size="sm"
                variant={erase ? "default" : "outline"}
                aria-pressed={erase}
                onClick={() => setErase(true)}
              >
                <Eraser aria-hidden="true" />
                Erase
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                // Not `disabled`: that drops focus out of the dialog and Escape stops.
                aria-disabled={!dirty}
                className="aria-disabled:opacity-50"
                onClick={() => setOps((all) => all.slice(0, -1))}
              >
                <Undo2 aria-hidden="true" />
                Undo
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-disabled={!dirty && base !== "ready"}
                className="aria-disabled:opacity-50"
                onClick={() => {
                  if (dirty || base === "ready")
                    setOps((all) => [...all, "clear"]);
                }}
              >
                <Trash2 aria-hidden="true" />
                Clear
              </Button>
              <label className="flex min-w-40 flex-1 items-center gap-2 text-xs">
                Brush size
                <input
                  type="range"
                  min={1}
                  max={25}
                  value={percent}
                  onChange={(e) => setPercent(Number(e.target.value))}
                  className="min-w-0 flex-1"
                />
              </label>
            </div>
            <div
              className="relative mx-auto overflow-hidden rounded-sm bg-black select-none"
              style={{
                aspectRatio: `${width} / ${height}`,
                width: `min(100%, calc(55dvh * ${width / height}))`,
              }}
            >
              <img
                src={api.preview.url(clip.name, "input", frame, {
                  max: 1280,
                  fmt: "webp",
                  rev: clip.preview_rev,
                })}
                crossOrigin="use-credentials"
                alt={`Frame ${frame}`}
                draggable={false}
                className="absolute inset-0 size-full"
                onLoad={(e) => {
                  const { naturalWidth, naturalHeight } = e.currentTarget;
                  if (isSideways(naturalWidth, naturalHeight, width, height))
                    setFrameProblem(
                      "This video is stored sideways, so a painted hint would not fit. Export it upright and upload it again.",
                    );
                  setFrameLoaded(true);
                }}
                onError={() =>
                  setFrameProblem(`Frame ${frame} could not be loaded.`)
                }
              />
              <canvas
                ref={canvasRef}
                width={width}
                height={height}
                aria-label="Painted subject"
                className="absolute inset-0 size-full cursor-crosshair touch-none opacity-50"
                onPointerDown={startStroke}
                onPointerMove={moveStroke}
                onPointerUp={endStroke}
                onPointerCancel={endStroke}
              />
            </div>
          </div>
        }
      />
      {confirmDiscard && (
        <ConfirmDialog
          role="alertdialog"
          title="Discard your drawing?"
          body="What you painted has not been saved."
          confirmLabel="Discard"
          cancelLabel="Keep painting"
          danger
          onCancel={() => setConfirmDiscard(false)}
          onConfirm={onClose}
        />
      )}
    </>,
    document.body,
  );
}
