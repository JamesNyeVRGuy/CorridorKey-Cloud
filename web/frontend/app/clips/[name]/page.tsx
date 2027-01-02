"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties } from "react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import {
  ChevronLeft,
  Download,
  MoreHorizontal,
  Play,
  RotateCcw,
  Trash2,
} from "lucide-react";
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { api } from "@/lib/api";
import type {
  AlphaHintInfo,
  Clip,
  InferenceParams,
  OutputConfig,
} from "@/lib/api";
import {
  DOWNLOAD_LABELS,
  pickPrimaryDownloadPass,
  primaryDownloadLabel,
  resolveAvailablePasses,
  resolveOutputPasses,
} from "@/lib/passes";
import {
  paramsForClip,
  paramsProblem,
  withV2Defaults,
} from "@/lib/inferenceDefaults";
import {
  countSelectedFrames,
  formatCreditsLeft,
  scaleEstimateMinutes,
} from "@/lib/credits";
import { getRetentionText } from "@/lib/retention";
import { refreshClips, useClips } from "@/lib/stores/clips";
import { useCredits } from "@/lib/stores/credits";
import { refreshJobs, useJobs } from "@/lib/stores/jobs";
import { useOrgs } from "@/lib/stores/orgs";
import {
  useDefaultOutputConfig,
  useDefaultParams,
} from "@/lib/stores/settings";
import { toast } from "@/lib/stores/toasts";
import { useLiveUpdates } from "@/lib/useLiveUpdates";
import { cn, stateLabel } from "@/lib/utils";
import { advancedSteps, getNextStep, rerunStep } from "./nextStep";
import type { StepId } from "./nextStep";
import styles from "./page.module.css";

type CostEstimates = Record<
  string,
  {
    estimated_gpu_minutes: number;
    estimated_gpu_seconds?: number;
    estimated_wall_clock_seconds: number;
    frame_count: number;
  }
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

  const runningJobs = useJobs((s) => s.runningJobs);
  const queuedJobs = useJobs((s) => s.queuedJobs);
  const allClips = useClips((s) => s.clips);
  const creditsAuthEnabled = useCredits((s) => s.authEnabled);
  const availableSeconds = useCredits((s) => s.availableSeconds);
  const creditsOrgId = useCredits((s) => s.orgId);
  const activeOrgId = useOrgs((s) => s.activeOrgId);

  const [clip, setClip] = useState<Clip | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState<number | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [currentFrame, setCurrentFrame] = useState(0);
  const [confirmDelete, setConfirmDelete] = useState(false);
  // Set while a menu item opens a dialog, so the menu doesn't steal focus back.
  const openingDialog = useRef(false);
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
    "cookie",
  );

  const patchParams = useCallback(
    (patch: Partial<InferenceParams>) => setParams((p) => ({ ...p, ...patch })),
    [],
  );

  // In/out marks from the viewer edit the frame range. Marking in after the
  // out point (or out before the in point) resets the other end.
  const lastFrame = Math.max(0, (clip?.frame_count ?? 1) - 1);
  const markIn = useCallback(
    (frame: number) =>
      setParams((p) => {
        const clamped = Math.max(0, Math.min(lastFrame, frame));
        return {
          ...p,
          frame_start: clamped,
          frame_end:
            p.frame_end == null || p.frame_end < clamped
              ? lastFrame
              : Math.min(lastFrame, p.frame_end),
        };
      }),
    [lastFrame],
  );
  const markOut = useCallback(
    (frame: number) =>
      setParams((p) => {
        const clamped = Math.max(0, Math.min(lastFrame, frame));
        return {
          ...p,
          frame_start:
            p.frame_start == null || p.frame_start > clamped ? 0 : p.frame_start,
          frame_end: clamped,
        };
      }),
    [lastFrame],
  );
  const clearMarks = useCallback(
    () => setParams((p) => ({ ...p, frame_start: null, frame_end: null })),
    [],
  );

  // Fetch the clip plus the cost estimate (no state writes).
  const fetchClip = useCallback(async () => {
    const c = await api.clips.get(clipName);
    const estimates: CostEstimates = {};
    if (c.frame_count > 0) {
      try {
        const est = await api.jobs.estimate("inference", c.frame_count, 1);
        estimates.inference = { ...est, frame_count: c.frame_count };
      } catch {
        /* the estimate is optional */
      }
    }
    return { clip: c, estimates };
  }, [clipName]);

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

  // Show the new hint at once: if the reload fails, the page and the next run are still right.
  async function hintChanged(hint: AlphaHintInfo | null) {
    setClip((c) => c && { ...c, alpha_hint: hint ?? { ...c.alpha_hint, present: false } });
    await loadClip();
  }

  useEffect(() => {
    setNow(Date.now() / 1000);
  }, []);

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

  // Catch up after a (re)connect; a failure keeps what is on screen.
  useLiveUpdates(["jobs", `clip:${clipName}`], () => {
    fetchClip()
      .then((res) => applyClip(res.clip, res.estimates))
      .catch(() => {});
  });

  // Refresh when the clips store reports a state or preview revision change.
  useEffect(() => {
    if (allClips.length === 0 || loading || !clip) return;
    const updated = allClips.find((c) => c.name === clipName);
    if (
      updated &&
      (updated.state !== clip.state ||
        (updated.preview_rev ?? "") !== (clip.preview_rev ?? ""))
    ) {
      void loadClip();
    }
  }, [allClips, loading, clip, clipName, loadClip]);

  const outputPasses = useMemo(() => resolveOutputPasses(clip), [clip]);
  const availablePasses = useMemo(() => resolveAvailablePasses(clip), [clip]);
  const primaryDownloadPass = useMemo(
    () => pickPrimaryDownloadPass(outputPasses),
    [outputPasses],
  );
  const hasDownloadableOutputs = outputPasses.length > 0;
  const retentionNotice = useMemo(
    () =>
      clip && now != null
        ? getRetentionText({
            retention: clip.retention,
            hasOutputs: hasDownloadableOutputs,
            now,
          }).notice
        : null,
    [clip, hasDownloadableOutputs, now],
  );

  const activeJobForClip =
    runningJobs.find(
      (j) => j.clip_name === clipName && j.status === "running",
    ) ??
    queuedJobs.find((j) => j.clip_name === clipName) ??
    null;
  const completedFrames =
    activeJobForClip?.status === "running" &&
    activeJobForClip.phase !== "first_pass"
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
        api.jobs.submitInference([clip!.name], submitParams, outputConfig),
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
    clip
      ? { ...clip, has_outputs: clip.has_outputs && hasDownloadableOutputs }
      : { state: "RAW", has_outputs: false, error_message: null },
    activeJobForClip,
  );
  const frameTotal = clip?.frame_count ?? 0;
  const ranged = params.frame_start != null || params.frame_end != null;
  const selectedFrames = ranged
    ? (params.frame_end ?? frameTotal - 1) - (params.frame_start ?? 0) + 1
    : frameTotal;
  const billableFrames = countSelectedFrames(
    params.frame_start,
    params.frame_end,
    frameTotal,
  );
  const estimateMinutes = (() => {
    if (!clip || billableFrames == null || nextStep.estimateTypes.length === 0)
      return null;
    let total = 0;
    for (const t of nextStep.estimateTypes) {
      const est = costEstimates[t];
      if (!est) return null;
      const scaled = scaleEstimateMinutes(
        est.estimated_gpu_minutes,
        est.frame_count,
        billableFrames,
        est.estimated_gpu_seconds,
      );
      if (scaled == null) return null;
      total += scaled;
    }
    return total;
  })();
  const currentCredits =
    creditsAuthEnabled && activeOrgId && creditsOrgId === activeOrgId
      ? availableSeconds
      : null;
  const creditsLabel = formatCreditsLeft(currentCredits);
  const exceedsCredits =
    estimateMinutes != null &&
    currentCredits != null &&
    estimateMinutes * 60 > Math.max(0, currentCredits);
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
  const rerun = rerunStep(advancedList, nextStep.kind);
  const menuSteps = advancedList.filter((id) => id !== rerun);
  const shared = { params, onChange: patchParams };
  // One line above the run button: what blocks the run, else the next step.
  const showProblem = Boolean(
    problem &&
      (nextStep.kind === "pipeline" ||
        nextStep.kind === "inference" ||
        advancedList.some((id) => id !== "extract")),
  );
  const statusIsError = showProblem || nextStep.kind === "error";
  const statusText = showProblem
    ? problem
    : nextStep.kind === "active"
      ? `${nextStep.title} · ${nextStep.description}`
      : nextStep.kind === "error"
        ? nextStep.description
        : nextStep.kind === "download"
          ? "Outputs ready"
          : ranged
            ? `${selectedFrames} of ${frameTotal} frames`
            : `${frameTotal} frames`;

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <Link href="/clips" className={styles["back-link"]} title="Back to clips">
          <ChevronLeft className="size-4" aria-hidden="true" />
          <span className="sr-only">Clips</span>
        </Link>
        <h1 className={styles["page-title"]} title={clipName}>
          {clipName}
        </h1>
        {clip && (
          <span className={styles["clip-meta"]}>
            {clipMeta(clip)}
          </span>
        )}
        {clip && (
          <span
            className={cn(
              styles["state-pill"],
              clip.state === "ERROR" && styles["state-pill-error"],
            )}
            data-tour="clip-state"
            style={
              {
                "--pill-color": `var(--state-${clip.state.toLowerCase()})`,
              } as CSSProperties
            }
          >
            {stateLabel(clip.state)}
          </span>
        )}
      </header>

      {loading ? (
        <div className={styles["loading-state"]}>Loading…</div>
      ) : error && !clip ? (
        // A failed refresh keeps the clip, and whatever is open on it.
        <div role="alert" className={styles["error-banner"]}>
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
              inPoint={params.frame_start}
              outPoint={params.frame_end}
              onMarkIn={clip.frame_count > 1 ? markIn : undefined}
              onMarkOut={clip.frame_count > 1 ? markOut : undefined}
              onClearMarks={clearMarks}
              retentionNotice={retentionNotice}
            />
          </div>

          <aside className={styles.inspector} aria-label="Clip settings">
            <div className={styles["inspector-body"]}>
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
                  rememberSelection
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
                  onHintChanged={hintChanged}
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
            </div>

            <footer className={styles.deliver}>
              {activeJobForClip?.status === "running" && (
                <div className="mb-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--surface-3)]">
                  <div
                    className={cn(
                      "h-full rounded-full transition-[width] duration-300 motion-reduce:transition-none",
                      activeJobForClip.phase === "first_pass"
                        ? "bg-[var(--progress-prepass)]"
                        : activeJobForClip.phase === "uploading"
                          ? "bg-[var(--progress-uploading)]"
                          : "bg-[var(--accent)]",
                      ((activeJobForClip.phase === "first_pass" &&
                        (activeJobForClip.phase_total ?? 0) === 0) ||
                        (activeJobForClip.phase === "uploading" &&
                          ((activeJobForClip.phase_total ?? 0) === 0 ||
                            (activeJobForClip.phase_current ?? 0) === 0))) &&
                        "animate-pulse motion-reduce:animate-none",
                    )}
                    style={{
                      width: `${
                        activeJobForClip.phase === "first_pass"
                          ? (activeJobForClip.phase_total ?? 0) > 0
                            ? Math.min(
                                100,
                                ((activeJobForClip.phase_current ?? 0) /
                                  (activeJobForClip.phase_total ?? 1)) *
                                  100,
                              )
                            : 30
                          : activeJobForClip.phase === "uploading"
                            ? (activeJobForClip.phase_total ?? 0) > 0 &&
                              (activeJobForClip.phase_current ?? 0) > 0
                              ? Math.min(
                                  100,
                                  ((activeJobForClip.phase_current ?? 0) /
                                    (activeJobForClip.phase_total ?? 1)) *
                                    100,
                                )
                              : 30
                            : activeJobForClip.total_frames > 0
                              ? Math.min(
                                  100,
                                  (activeJobForClip.current_frame /
                                    activeJobForClip.total_frames) *
                                    100,
                                )
                              : 0
                      }%`,
                    }}
                  />
                </div>
              )}
              <div className="flex min-h-4 min-w-0 flex-wrap items-start justify-between gap-x-2 gap-y-0.5 text-xs leading-snug">
                <span
                  className={cn(
                    // Wraps (up to a few lines) so long errors stay readable on touch.
                    "line-clamp-4 min-w-0 [overflow-wrap:anywhere]",
                    statusIsError
                      ? "text-destructive"
                      : activeJobForClip?.status === "running" &&
                          activeJobForClip.phase === "first_pass"
                        ? "text-[var(--progress-prepass)]"
                        : activeJobForClip?.status === "running" &&
                            activeJobForClip.phase === "uploading"
                          ? "text-[var(--progress-uploading)]"
                          : "text-muted-foreground",
                  )}
                  role={statusIsError ? "alert" : undefined}
                  title={statusText ?? undefined}
                >
                  {statusText}
                </span>
                {estimateMinutes != null && (
                  <span
                    className={cn(
                      "min-w-0 tabular-nums [overflow-wrap:anywhere]",
                      exceedsCredits ? "text-destructive" : "text-muted-foreground",
                    )}
                    data-tour="clip-cost"
                    title="Fixed price per frame. Free when your own GPU runs it."
                  >
                    {creditsLabel
                      ? exceedsCredits
                        ? `${estimateMinutes.toFixed(1)} GPU min, only ${creditsLabel}`
                        : `${estimateMinutes.toFixed(1)} GPU min · ${creditsLabel}`
                      : `${estimateMinutes.toFixed(1)} GPU min`}
                  </span>
                )}
              </div>
              <div className="flex gap-2">
                {nextStep.kind === "active" && (
                  <Button asChild variant="outline" className="flex-1">
                    <Link href="/jobs">View in Jobs</Link>
                  </Button>
                )}
                {nextStep.kind === "download" && primaryDownloadPass && (
                  <Button asChild className="flex-1">
                    <a
                      href={api.preview.downloadUrl(
                        clip.name,
                        primaryDownloadPass,
                      )}
                    >
                      <Download aria-hidden="true" />
                      {primaryDownloadLabel(primaryDownloadPass)}
                    </a>
                  </Button>
                )}
                {rerun && (
                  <Button
                    variant="outline"
                    onClick={() => void stepActions[rerun]()}
                    disabled={submitting || problem != null}
                    title="Key the clip again with these settings. New frames replace the current ones."
                  >
                    <RotateCcw aria-hidden="true" />
                    Re-run
                  </Button>
                )}
                {(nextStep.kind === "pipeline" ||
                  nextStep.kind === "inference") && (
                  <Button
                    className="flex-1"
                    onClick={
                      nextStep.kind === "pipeline" ? runPipeline : runInference
                    }
                    disabled={submitting || problem != null}
                    data-tour="clip-pipeline"
                  >
                    <Play aria-hidden="true" />
                    {nextStep.kind === "pipeline"
                      ? "Run pipeline"
                      : "Run inference"}
                  </Button>
                )}
                {nextStep.kind === "error" && (
                  <Button
                    variant="outline"
                    className="flex-1 text-destructive hover:bg-destructive/15 hover:text-destructive"
                    onClick={() => setConfirmDelete(true)}
                  >
                    <Trash2 aria-hidden="true" />
                    Delete clip
                  </Button>
                )}
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="outline"
                      size="icon"
                      aria-label="More actions"
                      title="More actions"
                      data-tour={
                        [
                          menuSteps.length > 0 && "clip-individual",
                          hasDownloadableOutputs && "clip-download",
                        ]
                          .filter(Boolean)
                          .join(" ") || undefined
                      }
                    >
                      <MoreHorizontal aria-hidden="true" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="end"
                    side="top"
                    className="w-64"
                    onCloseAutoFocus={(e) => {
                      // Open the delete dialog only once the menu (and its focus
                      // trap) is gone, and don't send focus back to the trigger
                      // behind the dialog's backdrop.
                      if (openingDialog.current) {
                        e.preventDefault();
                        openingDialog.current = false;
                        setConfirmDelete(true);
                      }
                    }}
                  >
                    {menuSteps.length > 0 && (
                      <>
                        <DropdownMenuLabel>Steps</DropdownMenuLabel>
                        {menuSteps.map((id) => (
                          <DropdownMenuItem
                            key={id}
                            disabled={
                              submitting ||
                              activeJobForClip != null ||
                              (id !== "extract" && problem != null)
                            }
                            onSelect={() => void stepActions[id]()}
                            className="items-start"
                          >
                            <Play aria-hidden="true" className="mt-0.5" />
                            <span className="grid gap-0.5">
                              <span>
                                {STEP_BUTTONS[id]}
                              </span>
                              <span className="text-[11px] leading-snug text-muted-foreground">
                                {STEP_DESCRIPTIONS[id]}
                              </span>
                            </span>
                          </DropdownMenuItem>
                        ))}
                        <DropdownMenuSeparator />
                      </>
                    )}
                    {hasDownloadableOutputs && (
                      <>
                        <DropdownMenuLabel>Download</DropdownMenuLabel>
                        {retentionNotice && (
                          <p
                            className={cn(
                              "px-2 pb-1.5 text-xs leading-snug",
                              retentionNotice.urgent
                                ? "text-[var(--state-raw)]"
                                : "text-muted-foreground",
                            )}
                          >
                            {retentionNotice.text}
                          </p>
                        )}
                        {outputPasses.map((pass) => (
                          <DropdownMenuItem key={pass} asChild>
                            <a href={api.preview.downloadUrl(clip.name, pass)}>
                              <Download aria-hidden="true" />
                              {DOWNLOAD_LABELS[pass]}
                            </a>
                          </DropdownMenuItem>
                        ))}
                        <DropdownMenuSeparator />
                      </>
                    )}
                    <DropdownMenuItem
                      variant="destructive"
                      disabled={submitting}
                      onSelect={() => {
                        openingDialog.current = true;
                      }}
                    >
                      <Trash2 aria-hidden="true" />
                      Delete clip
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
              {retentionNotice && (
                <p
                  className={cn(
                    "text-xs leading-snug [overflow-wrap:anywhere]",
                    retentionNotice.urgent
                      ? "text-[var(--state-raw)]"
                      : "text-muted-foreground",
                  )}
                >
                  {retentionNotice.text}
                </p>
              )}
            </footer>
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
