"use client";

import { useId } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { FieldHint, SwitchField } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

function FrameInput({
  label,
  value,
  max,
  currentFrame,
  onChange,
}: {
  label: string;
  value: number;
  max: number;
  currentFrame: number;
  onChange: (frame: number) => void;
}) {
  const id = useId();
  return (
    <div className="grid gap-2">
      <Label htmlFor={id}>{label}</Label>
      <div className="flex gap-2">
        <Input
          id={id}
          type="number"
          inputMode="numeric"
          className="h-8 font-mono text-xs tabular-nums"
          min={0}
          max={max}
          value={value}
          onChange={(e) => {
            const next = e.currentTarget.valueAsNumber;
            if (!Number.isNaN(next))
              onChange(Math.min(max, Math.max(0, Math.round(next))));
          }}
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => onChange(currentFrame)}
          title={`Use the viewer's current frame (${currentFrame})`}
        >
          Current
        </Button>
      </div>
    </div>
  );
}

export default function FrameRangeSection({
  params,
  onChange,
  frameCount,
  currentFrame,
}: ParamsSectionProps & { frameCount: number; currentFrame: number }) {
  const last = Math.max(0, frameCount - 1);
  const allFrames = params.frame_start == null && params.frame_end == null;
  const start = params.frame_start ?? 0;
  const end = params.frame_end ?? last;
  const invalid = !allFrames && start > end;
  const selected = invalid ? 0 : end - start + 1;

  return (
    <InspectorSection
      value="frames"
      title="Frame range"
      summary={allFrames ? "All frames" : `${start}–${end}`}
    >
      <SwitchField
        label="All frames"
        checked={allFrames}
        onChange={(all) =>
          onChange(
            all
              ? { frame_start: null, frame_end: null }
              : { frame_start: 0, frame_end: last },
          )
        }
      />
      {!allFrames && (
        <>
          <div className="grid grid-cols-2 gap-3">
            <FrameInput
              label="Start"
              value={start}
              max={last}
              currentFrame={currentFrame}
              onChange={(frame_start) =>
                onChange({ frame_start, frame_end: end })
              }
            />
            <FrameInput
              label="End"
              value={end}
              max={last}
              currentFrame={currentFrame}
              onChange={(frame_end) =>
                onChange({ frame_start: start, frame_end })
              }
            />
          </div>
          {invalid ? (
            <p role="alert" className="text-xs text-destructive">
              Start must not be after end.
            </p>
          ) : (
            <FieldHint>
              {selected} of {frameCount} frames. Output keeps the source frame
              numbers.
            </FieldHint>
          )}
        </>
      )}
    </InspectorSection>
  );
}
