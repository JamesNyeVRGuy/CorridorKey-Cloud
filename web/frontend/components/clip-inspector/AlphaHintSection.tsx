"use client";

import { useRef, useState } from "react";
import type { ChangeEvent } from "react";
import { ImageUp, Trash2 } from "lucide-react";
import ConfirmDialog from "@/components/ConfirmDialog";
import { Button } from "@/components/ui/button";
import { Progress } from "@/components/ui/progress";
import { api } from "@/lib/api";
import type { AlphaHintParams, Clip } from "@/lib/api";
import { alphaHintProblem, DEFAULT_ALPHA_HINT } from "@/lib/inferenceDefaults";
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
  onHintChanged,
}: ParamsSectionProps & {
  clip: Clip;
  onHintChanged: () => Promise<void>;
}) {
  const fileRef = useRef<HTMLInputElement>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmRemove, setConfirmRemove] = useState(false);

  const hint = clip.alpha_hint;
  const present = Boolean(hint?.present);
  const settings: AlphaHintParams = params.alpha_hint ?? DEFAULT_ALPHA_HINT;
  const setHint = (patch: Partial<AlphaHintParams>) =>
    onChange({ alpha_hint: { ...settings, ...patch } });
  // A single image always keys the first processed frame (set on submit).
  const referenceFrame = params.frame_start ?? 0;
  const mismatch = alphaHintProblem(params, clip);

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
      // No settings write here: with no hint attached the switch reads off and
      // submit drops the hint, so there is nothing stale to overwrite.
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
      <div className="flex items-center gap-2.5 rounded-md border border-border bg-white/[0.02] p-1.5">
        <div className="grid size-10 shrink-0 place-items-center overflow-hidden rounded-sm bg-black/60">
          {present ? (
            <img
              src={api.alphaHints.previewUrl(clip.name, 0, hint.uploaded_at)}
              crossOrigin="use-credentials"
              alt="Alpha hint preview"
              className="size-full object-contain"
            />
          ) : (
            <ImageUp
              className="size-4 text-muted-foreground"
              aria-hidden="true"
            />
          )}
        </div>
        <div className="min-w-0 flex-1">
          <p className="truncate text-xs text-foreground">
            {present ? (hint.filename ?? "Alpha hint") : "No hint"}
          </p>
          <p className="truncate text-[11px] text-muted-foreground">
            {description}
          </p>
        </div>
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
          className="h-7 px-2 text-[11px]"
          disabled={progress != null}
          onClick={() => fileRef.current?.click()}
          title="A matte image, a matte video, or a ZIP of matte frames, at the clip's resolution"
        >
          <ImageUp aria-hidden="true" />
          {present ? "Replace" : "Upload"}
        </Button>
        {present && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="size-7 text-destructive hover:bg-destructive/15 hover:text-destructive"
            onClick={() => setConfirmRemove(true)}
            aria-label="Remove alpha hint"
            title="Remove alpha hint"
          >
            <Trash2 aria-hidden="true" />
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

      <SwitchField
        label="Use alpha hint"
        info="Guides the key with your own rough matte: an image for the first processed frame, or a sequence matching the clip or range."
        checked={present && settings.enabled}
        disabled={!present}
        onChange={(enabled) => setHint({ enabled })}
      />

      {present && settings.enabled && (
        <>
          <SliderField
            label="Strength"
            defaultValue={0.95}
            info="How strongly the model trusts your hint."
            value={settings.strength}
            min={0}
            max={1}
            step={0.01}
            onChange={(strength) => setHint({ strength })}
          />
          <SwitchField
            label="Carry forward"
            info="Reuse the model's own matte as the hint for later frames."
            checked={settings.carry}
            onChange={(carry) => setHint({ carry })}
          />
          <SliderField
            label="Carried"
            defaultValue={0.95}
            info="How strongly the model trusts its own carried-forward matte on later frames."
            value={settings.internal_strength}
            min={0}
            max={1}
            step={0.01}
            disabled={!settings.carry}
            onChange={(internal_strength) => setHint({ internal_strength })}
          />
          {hint.kind === "image" && (
            <FieldHint>
              Image applies to frame {referenceFrame} (first processed).
            </FieldHint>
          )}
          {mismatch && (
            <p role="alert" className="text-xs text-destructive">
              {mismatch}
            </p>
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
