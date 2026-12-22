"use client";

import { useId, useRef, useState } from "react";
import type { ChangeEvent } from "react";
import { ImageUp, Trash2 } from "lucide-react";
import ConfirmDialog from "@/components/ConfirmDialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { api } from "@/lib/api";
import type { AlphaHintParams, Clip } from "@/lib/api";
import { DEFAULT_ALPHA_HINT } from "@/lib/inferenceDefaults";
import { FieldHint, SliderField, SwitchField } from "./fields";
import InspectorSection from "./InspectorSection";
import type { ParamsSectionProps } from "./types";

const ACCEPT =
  "image/png,image/jpeg,image/tiff,.exr,video/mp4,video/quicktime,.zip";

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export default function AlphaHintSection({
  params,
  onChange,
  clip,
  currentFrame,
  onHintChanged,
}: ParamsSectionProps & {
  clip: Clip;
  currentFrame: number;
  onHintChanged: () => Promise<void>;
}) {
  const fileRef = useRef<HTMLInputElement>(null);
  const referenceId = useId();
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmRemove, setConfirmRemove] = useState(false);

  const hint = clip.alpha_hint;
  const present = Boolean(hint?.present);
  const settings: AlphaHintParams = params.alpha_hint ?? DEFAULT_ALPHA_HINT;
  const setHint = (patch: Partial<AlphaHintParams>) =>
    onChange({ alpha_hint: { ...settings, ...patch } });
  const last = Math.max(0, clip.frame_count - 1);

  async function upload(e: ChangeEvent<HTMLInputElement>) {
    const input = e.currentTarget;
    const file = input.files?.[0];
    if (!file) return;
    setError(null);
    setProgress(0);
    try {
      await api.upload.alphaHint(clip.name, file, (loaded, total) =>
        setProgress(total > 0 ? Math.round((loaded / total) * 100) : 0),
      );
      await onHintChanged();
    } catch (err) {
      setError(errMsg(err));
    } finally {
      setProgress(null);
      input.value = "";
    }
  }

  async function remove() {
    try {
      await api.alphaHints.remove(clip.name);
      setHint({ enabled: false });
      setConfirmRemove(false);
      await onHintChanged();
    } catch (err) {
      setError(errMsg(err));
      setConfirmRemove(false);
    }
  }

  const summary = !present ? "None" : settings.enabled ? "On" : "Off";
  const description = !present
    ? "No hint attached"
    : hint.kind === "image"
      ? `Image · ${hint.width}×${hint.height}`
      : `Sequence · ${hint.frames} frames · ${hint.width}×${hint.height}`;

  return (
    <InspectorSection value="hint" title="Alpha Hint" summary={summary}>
      <div className="flex items-center gap-3 rounded-md border border-border bg-white/[0.02] p-2">
        <div className="grid size-14 shrink-0 place-items-center overflow-hidden rounded-sm bg-black/60">
          {present ? (
            <img
              src={api.alphaHints.previewUrl(clip.name)}
              crossOrigin="use-credentials"
              alt="Alpha hint preview"
              className="size-full object-contain"
            />
          ) : (
            <ImageUp
              className="size-5 text-muted-foreground"
              aria-hidden="true"
            />
          )}
        </div>
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm text-foreground">
            {present ? (hint.filename ?? "Alpha hint") : "No hint"}
          </p>
          <p className="truncate text-xs text-muted-foreground">
            {description}
          </p>
        </div>
      </div>

      <div className="flex gap-2">
        <input
          ref={fileRef}
          type="file"
          accept={ACCEPT}
          className="hidden"
          onChange={upload}
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="flex-1"
          disabled={progress != null}
          onClick={() => fileRef.current?.click()}
        >
          <ImageUp aria-hidden="true" />
          {present ? "Replace hint" : "Upload hint"}
        </Button>
        {present && (
          <Button
            type="button"
            variant="destructive"
            size="sm"
            onClick={() => setConfirmRemove(true)}
          >
            <Trash2 aria-hidden="true" />
            Remove
          </Button>
        )}
      </div>
      {progress != null && (
        <Progress value={progress} aria-label="Alpha hint upload progress" />
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      <FieldHint>
        A matte image, a matte video, or a ZIP of matte frames, at the
        clip&apos;s resolution.
      </FieldHint>

      <SwitchField
        label="Use alpha hint"
        checked={present && settings.enabled}
        disabled={!present}
        onChange={(enabled) => setHint({ enabled })}
      />

      {present && settings.enabled && (
        <>
          <SliderField
            label="Hint strength"
            value={settings.strength}
            min={0}
            max={1}
            step={0.01}
            onChange={(strength) => setHint({ strength })}
          />
          <SliderField
            label="Internal hint strength"
            value={settings.internal_strength}
            min={0}
            max={1}
            step={0.01}
            onChange={(internal_strength) => setHint({ internal_strength })}
          />
          <SwitchField
            label="Carry hint forward"
            description="Reuse the model's own matte as the hint for later frames."
            checked={settings.carry}
            onChange={(carry) => setHint({ carry })}
          />
          {hint.kind === "image" && (
            <div className="grid gap-2">
              <Label htmlFor={referenceId}>Reference frame</Label>
              <div className="flex gap-2">
                <Input
                  id={referenceId}
                  type="number"
                  inputMode="numeric"
                  className="h-8 font-mono text-xs tabular-nums"
                  min={0}
                  max={last}
                  value={settings.reference_frame}
                  onChange={(e) => {
                    const next = e.currentTarget.valueAsNumber;
                    if (!Number.isNaN(next))
                      setHint({
                        reference_frame: Math.min(
                          last,
                          Math.max(0, Math.round(next)),
                        ),
                      });
                  }}
                />
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => setHint({ reference_frame: currentFrame })}
                  title={`Use the viewer's current frame (${currentFrame})`}
                >
                  Current
                </Button>
              </div>
              <FieldHint>The frame this hint image was drawn for.</FieldHint>
            </div>
          )}
        </>
      )}

      {confirmRemove && (
        <ConfirmDialog
          title="Remove alpha hint?"
          body="This deletes the uploaded hint from this clip."
          confirmLabel="Remove"
          danger
          onCancel={() => setConfirmRemove(false)}
          onConfirm={remove}
        />
      )}
    </InspectorSection>
  );
}
