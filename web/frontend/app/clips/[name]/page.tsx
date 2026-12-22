"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import type { CSSProperties } from "react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { ChevronLeft, Download, Trash2 } from "lucide-react";
import AlphaHintSection from "@/components/clip-inspector/AlphaHintSection";
import DespillSection from "@/components/clip-inspector/DespillSection";
import FrameRangeSection from "@/components/clip-inspector/FrameRangeSection";
import LinearSection from "@/components/clip-inspector/LinearSection";
import OutputSection from "@/components/clip-inspector/OutputSection";
import PresetsSection from "@/components/clip-inspector/PresetsSection";
import TimeAwarenessSection from "@/components/clip-inspector/TimeAwarenessSection";
import { useOpenSections } from "@/components/clip-inspector/useOpenSections";
import ConfirmDialog from "@/components/ConfirmDialog";
import FrameViewer from "@/components/FrameViewer";
import { Accordion } from "@/components/ui/accordion";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import type { Clip, InferenceParams, OutputConfig } from "@/lib/api";
import {
  paramsForClip,
  paramsProblem,
  withV2Defaults,
} from "@/lib/inferenceDefaults";
import { refreshClips, useClips } from "@/lib/stores/clips";
import { refreshJobs, useJobs } from "@/lib/stores/jobs";
import {
  useAutoShard,
  useDefaultOutputConfig,
  useDefaultParams,
} from "@/lib/stores/settings";
import { toast } from "@/lib/stores/toasts";
import { cn } from "@/lib/utils";
import { advancedSteps, getNextStep } from "./nextStep";
import type { StepId } from "./nextStep";
import styles from "./page.module.css";

type CostEstimates = Record<
  string,
  { estimated_gpu_minutes: number; estimated_wall_clock_seconds: number }
>;

const STEP_BUTTONS: Record<StepId, string> = {
  extract: "Extract frames",
  inference: "Run inference",
  pipeline: "Re-run pipeline",
};

const STEP_DESCRIPTIONS: Record<StepId, string> = {
  extract: "Split the uploaded video into frames.",
  inference: "Key the footage and write the output passes.",
  pipeline: "Run the whole pipeline again and replace the current outputs.",
};

const DOWNLOADS = [
  { pass: "processed", label: "Processed" },
  { pass: "fg", label: "Foreground" },
  { pass: "matte", label: "Matte" },
  { pass: "comp", label: "Comp" },
];

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function clipMeta(clip: Clip): string {
  const parts = [`${clip.frame_count} frames`];
  if (clip.input_asset) parts.push(clip.input_asset.asset_type);
  if (clip.width && clip.height) parts.push(`${clip.width}×${clip.height}`);
  if (clip.fps) parts.push(`${clip.fps} fps`);
  return parts.join(" · ");
}

export default function ClipDetailPage() {
  const router = useRouter();
  const routeParams = useParams<{ name: string }>();
  const clipName = useMemo(() => {
    try {
      return decodeURIComponent(routeParams.name);
    } catch {
      return routeParams.name;
    }
  }, [routeParams.name]);

  const autoShard = useAutoShard((s) => s);
  const runningJobs = useJobs((s) => s.runningJobs);
  const queuedJobs = useJobs((s) => s.queuedJobs);
  const allClips = useClips((s) => s.clips);

  const [clip, setClip] = useState<Clip | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [currentFrame, setCurrentFrame] = useState(0);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [costEstimates, setCostEstimates] = useState<CostEstimates>({});
  // Snapshot of the persisted defaults, taken once when the page mounts.
  const [params, setParams] = useState<InferenceParams>(() =>
    withV2Defaults(useDefaultParams.getState()),
  );
  const [outputConfig, setOutputConfig] = useState<OutputConfig>(() => ({
    ...useDefaultOutputConfig.getState(),
  }));
  const [openSections, setOpenSections] = useOpenSections(
    "ck-clip-inspector-open",
    ["time", "frames", "hint", "despill", "output"],
  );

  const patchParams = useCallback(
    (patch: Partial<InferenceParams>) => setParams((p) => ({ ...p, ...patch })),
    [],
  );

  // Fetch the clip plus the cost estimate (no state writes).
  const fetchClip = useCallback(async () => {
    const c = await api.clips.get(clipName);
    const estimates: CostEstimates = {};
    if (c.frame_count > 0) {
      try {
        estimates.inference = await api.jobs.estimate(
          "inference",
          c.frame_count,
          autoShard ? 0 : 1,
        );
      } catch {
        /* the estimate is optional */
      }
    }
    return { clip: c, estimates };
  }, [clipName, autoShard]);

  const applyClip = useCallback((next: Clip, estimates: CostEstimates) => {
    setClip(next);
    // A hint can only stay enabled while the clip still has one.
    setParams((p) =>
      p.alpha_hint?.enabled && !next.alpha_hint?.present
        ? { ...p, alpha_hint: { ...p.alpha_hint, enabled: false } }
        : p,
    );
    if (next.frame_count > 0) setCostEstimates(estimates);
  }, []);

  const loadClip = useCallback(async () => {
    setError(null);
    try {
      const res = await fetchClip();
      applyClip(res.clip, res.estimates);
    } catch (e) {
      setError(errMsg(e));
    } finally {
      setLoading(false);
    }
  }, [fetchClip, applyClip]);

  useEffect(() => {
    let cancelled = false;
    fetchClip()
      .then((res) => {
        if (cancelled) return;
        applyClip(res.clip, res.estimates);
        setError(null);
      })
      .catch((e) => {
        if (!cancelled) setError(errMsg(e));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [fetchClip, applyClip]);

  // Refresh when the clips store reports a state change (e.g. a job finished).
  useEffect(() => {
    if (allClips.length === 0 || loading || !clip) return;
    const updated = allClips.find((c) => c.name === clipName);
    if (updated && updated.state !== clip.state) void loadClip();
  }, [allClips, loading, clip, clipName, loadClip]);

  const availablePasses = useMemo(() => {
    const passes = ["input"];
    if (clip?.alpha_asset) passes.push("alpha");
    if (clip?.has_outputs) passes.push("fg", "matte", "comp", "processed");
    return passes;
  }, [clip]);

  const activeJobForClip =
    runningJobs.find(
      (j) => j.clip_name === clipName && j.status === "running",
    ) ??
    queuedJobs.find((j) => j.clip_name === clipName) ??
    null;
  const completedFrames =
    activeJobForClip?.status === "running"
      ? activeJobForClip.current_frame
      : -1;

  async function submit(
    action: () => Promise<unknown>,
    successMessage: string,
  ) {
    if (!clip) return;
    setSubmitting(true);
    try {
      await action();
      toast.success(successMessage);
      await refreshJobs();
    } catch (e) {
      toast.error(errMsg(e));
    } finally {
      setSubmitting(false);
    }
  }

  const problem = clip ? paramsProblem(params, clip) : null;
  const submitParams = clip ? paramsForClip(params, clip) : params;

  const runPipeline = () =>
    submit(
      () =>
        api.jobs.submitPipeline(
          [clip!.name],
          undefined,
          submitParams,
          outputConfig,
        ),
      "Pipeline started",
    );
  const extractFrames = () =>
    submit(() => api.jobs.submitExtract([clip!.name]), "Extraction started");
  const runInference = () =>
    submit(
      () =>
        autoShard
          ? api.jobs.submitShardedInference(
              [clip!.name],
              submitParams,
              outputConfig,
            )
          : api.jobs.submitInference([clip!.name], submitParams, outputConfig),
      "Inference started",
    );
  const stepActions: Record<StepId, () => Promise<void>> = {
    extract: extractFrames,
    inference: runInference,
    pipeline: runPipeline,
  };

  async function deleteClip() {
    if (!clip) return;
    try {
      await api.clips.delete(clip.name);
      await refreshClips();
      router.push("/clips");
    } catch (e) {
      toast.error(errMsg(e));
      setConfirmDelete(false);
    }
  }

  const nextStep = getNextStep(
    clip ?? { state: "RAW", has_outputs: false, error_message: null },
    activeJobForClip,
  );
  const estimateMinutes = (() => {
    if (!clip || clip.frame_count <= 0 || nextStep.estimateTypes.length === 0)
      return null;
    let total = 0;
    for (const t of nextStep.estimateTypes) {
      const est = costEstimates[t];
      if (!est) return null;
      total += est.estimated_gpu_minutes;
    }
    return total;
  })();
  const advancedList: StepId[] = clip
    ? advancedSteps(
        {
          canExtract: clip.state === "EXTRACTING",
          canRunInference: clip.state === "READY" || clip.state === "COMPLETE",
          canRunPipeline:
            clip.state === "EXTRACTING" ||
            clip.state === "RAW" ||
            clip.state === "READY",
          hasOutputs: clip.has_outputs,
        },
        nextStep.kind,
      )
    : [];
  const shared = { params, onChange: patchParams };

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles["title-row"]}>
          <Link href="/clips" className={styles["back-link"]}>
            <ChevronLeft className="size-4" aria-hidden="true" />
            Clips
          </Link>
          <h1 className={styles["page-title"]}>{clipName}</h1>
          {clip && (
            <span
              className={cn(
                styles["state-pill"],
                clip.state === "ERROR" && styles["state-pill-error"],
                "mono",
              )}
              data-tour="clip-state"
              style={
                {
                  "--pill-color": `var(--state-${clip.state.toLowerCase()})`,
                } as CSSProperties
              }
            >
              {clip.state}
            </span>
          )}
        </div>
        {clip && (
          <p className={cn(styles["clip-meta"], "mono")}>{clipMeta(clip)}</p>
        )}
      </header>

      {loading ? (
        <div className={styles["loading-state"]}>Loading…</div>
      ) : error ? (
        <div role="alert" className={cn(styles["error-banner"], "mono")}>
          {error}
        </div>
      ) : clip ? (
        <div className={styles["detail-layout"]}>
          <div className={styles["detail-main"]}>
            <FrameViewer
              fill
              clipName={clip.name}
              previewRev={clip.preview_rev}
              frameCount={clip.frame_count}
              availablePasses={availablePasses}
              completedFrames={completedFrames}
              onCurrentFrameChange={setCurrentFrame}
            />
          </div>

          <aside className={styles.inspector} aria-label="Clip settings">
            <section
              className={cn(
                "grid gap-3 rounded-lg border border-border bg-card p-4",
                nextStep.kind === "error" && "border-destructive/60",
              )}
            >
              <div className="grid gap-1">
                <span className="font-mono text-[11px] tracking-[0.12em] text-muted-foreground">
                  NEXT STEP
                </span>
                <h2
                  className={cn(
                    "text-[15px] font-semibold",
                    nextStep.kind === "error" && "text-destructive",
                  )}
                >
                  {nextStep.title}
                </h2>
                <p
                  className="text-xs leading-relaxed [overflow-wrap:anywhere] text-muted-foreground"
                  role={nextStep.kind === "error" ? "alert" : undefined}
                >
                  {nextStep.description}
                </p>
              </div>
              {nextStep.kind === "active" && (
                <Button asChild variant="outline">
                  <Link href="/jobs">View in Jobs</Link>
                </Button>
              )}
              {nextStep.kind === "download" && (
                <Button asChild size="lg">
                  <a href={api.preview.downloadUrl(clip.name, "processed")}>
                    <Download aria-hidden="true" />
                    Download EXR
                  </a>
                </Button>
              )}
              {nextStep.kind === "pipeline" && (
                <Button
                  size="lg"
                  onClick={runPipeline}
                  disabled={submitting || problem != null}
                  data-tour="clip-pipeline"
                >
                  Run pipeline
                </Button>
              )}
              {nextStep.kind === "inference" && (
                <Button
                  size="lg"
                  onClick={runInference}
                  disabled={submitting || problem != null}
                  data-tour="clip-pipeline"
                >
                  {autoShard ? "Run inference (sharded)" : "Run inference"}
                </Button>
              )}
              {problem &&
                (nextStep.kind === "pipeline" ||
                  nextStep.kind === "inference" ||
                  advancedList.some((id) => id !== "extract")) && (
                  <p role="alert" className="text-xs text-destructive">
                    {problem}
                  </p>
                )}
              {estimateMinutes != null && (
                <p
                  className="text-center font-mono text-xs text-muted-foreground"
                  data-tour="clip-cost"
                >
                  Estimated GPU time ~{estimateMinutes.toFixed(1)} min
                </p>
              )}
            </section>

            <Accordion
              type="multiple"
              value={openSections}
              onValueChange={setOpenSections}
              className="px-1"
              data-tour="clip-inference-form"
            >
              <PresetsSection
                {...shared}
                outputConfig={outputConfig}
                onOutputConfigChange={setOutputConfig}
              />
              <TimeAwarenessSection {...shared} />
              <FrameRangeSection
                {...shared}
                frameCount={clip.frame_count}
                currentFrame={currentFrame}
              />
              <AlphaHintSection
                {...shared}
                clip={clip}
                onHintChanged={loadClip}
              />
              <DespillSection {...shared} />
              <LinearSection
                {...shared}
                linearCapable={clip.linear_capable === true}
              />
              <OutputSection
                {...shared}
                outputConfig={outputConfig}
                onOutputConfigChange={setOutputConfig}
              />
            </Accordion>

            {advancedList.length > 0 && (
              <section
                className="grid gap-2 border-t border-border px-1 pt-4"
                data-tour="clip-individual"
              >
                <h3 className="font-mono text-[11px] tracking-[0.12em] text-muted-foreground">
                  OTHER STEPS
                </h3>
                {advancedList.map((id) => (
                  <div key={id} className="flex items-center gap-3">
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={stepActions[id]}
                      disabled={
                        submitting || (id !== "extract" && problem != null)
                      }
                    >
                      {id === "inference" && autoShard
                        ? "Run inference (sharded)"
                        : STEP_BUTTONS[id]}
                    </Button>
                    <span className="text-xs text-muted-foreground">
                      {STEP_DESCRIPTIONS[id]}
                    </span>
                  </div>
                ))}
              </section>
            )}

            {clip.has_outputs && (
              <section
                className="grid gap-2 border-t border-border px-1 pt-4"
                data-tour="clip-download"
              >
                <h3 className="font-mono text-[11px] tracking-[0.12em] text-muted-foreground">
                  DOWNLOADS
                </h3>
                <div className="flex flex-wrap gap-2">
                  {DOWNLOADS.map((d) => (
                    <Button key={d.pass} asChild variant="outline" size="sm">
                      <a href={api.preview.downloadUrl(clip.name, d.pass)}>
                        <Download aria-hidden="true" />
                        {d.label}
                      </a>
                    </Button>
                  ))}
                </div>
              </section>
            )}

            <div className="border-t border-border px-1 pt-4">
              <Button
                variant="ghost"
                size="sm"
                className="text-destructive hover:bg-destructive/15 hover:text-destructive"
                onClick={() => setConfirmDelete(true)}
                disabled={submitting}
              >
                <Trash2 aria-hidden="true" />
                Delete clip
              </Button>
            </div>
          </aside>
        </div>
      ) : null}

      {confirmDelete && clip && (
        <ConfirmDialog
          title={`Delete ${clip.name}?`}
          body="This deletes the clip and all of its files. This cannot be undone."
          confirmLabel="Delete"
          danger
          onCancel={() => setConfirmDelete(false)}
          onConfirm={deleteClip}
        />
      )}
    </div>
  );
}
