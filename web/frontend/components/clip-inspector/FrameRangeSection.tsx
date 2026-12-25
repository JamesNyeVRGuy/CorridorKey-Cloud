"use client";

import { useId } from "react";
import { LocateFixed } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  formatFrameLabel,
  formatFrameRangeSummary,
  lastFrameIndex,
} from "@/lib/frames";
import { FieldHint, FieldRow, NumberInput, SwitchField } from "./fields";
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
    <FieldRow label={label} htmlFor={id}>
      <NumberInput
        id={id}
        className="h-7 w-20 px-2 font-mono text-xs tabular-nums"
        min={0}
        max={max}
        value={value}
        onValueChange={onChange}
      />
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="h-7 px-2 text-[11px]"
        onClick={() => onChange(currentFrame)}
        title={`Set ${label.toLowerCase()} to frame ${currentFrame}`}
      >
        <LocateFixed aria-hidden="true" />
        {formatFrameLabel(currentFrame)}
      </Button>
    </FieldRow>
  );
}

export default function FrameRangeSection({
  params,
  onChange,
  frameCount,
  currentFrame,
}: ParamsSectionProps & { frameCount: number; currentFrame: number }) {
  const last = lastFrameIndex(frameCount);
  const allFrames = params.frame_start == null && params.frame_end == null;
  const start = params.frame_start ?? 0;
  const end = params.frame_end ?? last;
  const invalid = !allFrames && start > end;
  const selected = invalid ? 0 : end - start + 1;

  return (
    <InspectorSection
      value="frames"
      title="Frame range"
      summary={formatFrameRangeSummary(
        params.frame_start,
        params.frame_end,
        frameCount,
      )}
    >
      <SwitchField
        label="All frames"
        note={
          frameCount <= 0
            ? "A range can be picked once the clip's frames are available."
            : undefined
        }
        checked={allFrames}
        disabled={frameCount <= 0 && allFrames}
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
          <FrameInput
              label="In"
              value={start}
              max={last}
              currentFrame={currentFrame}
              onChange={(frame_start) =>
                onChange({ frame_start, frame_end: end })
              }
            />
            <FrameInput
              label="Out"
              value={end}
              max={last}
              currentFrame={currentFrame}
              onChange={(frame_end) =>
                onChange({ frame_start: start, frame_end })
              }
            />
          {invalid ? (
            <p role="alert" className="text-xs text-destructive">
              In must not be after out.
            </p>
          ) : (
            <FieldHint>
              {selected} of {frameCount} frames · output keeps source frame
              numbers
            </FieldHint>
          )}
        </>
      )}
    </InspectorSection>
  );
}
