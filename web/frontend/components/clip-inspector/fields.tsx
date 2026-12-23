"use client";

import { useId, useRef, useState } from "react";
import type { ComponentProps, ReactNode } from "react";
import { Info, RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function decimalsFor(step: number): number {
  const text = String(step);
  return text.includes(".") ? text.split(".")[1].length : 0;
}

/**
 * A number input that can be edited freely: partial text such as "", "0" or
 * "0." is kept while typing, in-range values apply as they are typed, and the
 * value is clamped to [min, max] on blur or Enter (Escape reverts).
 */
export function NumberInput({
  value,
  min,
  max,
  decimals = 0,
  onValueChange,
  ...props
}: Omit<ComponentProps<typeof Input>, "value" | "onChange" | "min" | "max"> & {
  value: number;
  min: number;
  max: number;
  /** Decimal places kept; 0 rounds to whole numbers. */
  decimals?: number;
  onValueChange: (value: number) => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  // Value when editing started, so Escape can undo edits already applied.
  const initial = useRef(value);
  const normalize = (n: number) => Number(n.toFixed(decimals));
  const parse = (text: string) =>
    text.trim() === "" ? Number.NaN : Number(text);

  function commit() {
    if (draft == null) return;
    const n = parse(draft);
    setDraft(null);
    if (Number.isNaN(n)) return;
    const next = normalize(clamp(n, min, max));
    initial.current = next;
    if (next !== value) onValueChange(next);
  }

  return (
    <Input
      type="number"
      inputMode={decimals > 0 ? "decimal" : "numeric"}
      {...props}
      className={cn(
        // No native spinners: they eat the narrow box; sliders and arrow keys step.
        "[appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none",
        props.className,
      )}
      min={min}
      max={max}
      value={draft ?? value.toFixed(decimals)}
      onFocus={(e) => {
        initial.current = value;
        props.onFocus?.(e);
      }}
      onChange={(e) => {
        const text = e.currentTarget.value;
        setDraft(text);
        const n = parse(text);
        if (!Number.isNaN(n) && n >= min && n <= max && normalize(n) !== value)
          onValueChange(normalize(n));
      }}
      onBlur={(e) => {
        commit();
        props.onBlur?.(e);
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") commit();
        if (e.key === "Escape") {
          setDraft(null);
          if (initial.current !== value) onValueChange(initial.current);
        }
        props.onKeyDown?.(e);
      }}
    />
  );
}

/** An ⓘ icon that shows an explanation on hover or focus. */
export function InfoTip({
  children,
  label,
}: {
  children: ReactNode;
  /** Field the tip explains, for the screen-reader name. */
  label?: string;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="inline-grid size-4 shrink-0 place-items-center rounded-full text-muted-foreground/70 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
          aria-label={label ? `About ${label}` : "More info"}
        >
          <Info className="size-3.5" aria-hidden="true" />
        </button>
      </TooltipTrigger>
      <TooltipContent side="left">{children}</TooltipContent>
    </Tooltip>
  );
}

/**
 * Resets a field to its default. Takes its space even when hidden so rows
 * stay aligned.
 */
export function ResetButton({
  visible,
  onReset,
  label,
}: {
  visible: boolean;
  onReset: () => void;
  label: string;
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon-sm"
      className={cn(
        "size-6 text-muted-foreground hover:text-foreground",
        !visible && "invisible",
      )}
      onClick={onReset}
      aria-label={`Reset ${label}`}
      title={`Reset ${label}`}
      tabIndex={visible ? 0 : -1}
    >
      <RotateCcw className="size-3.5" aria-hidden="true" />
    </Button>
  );
}

/** Label on the left (fixed width), control on the right. */
export function FieldRow({
  label,
  htmlFor,
  labelId,
  info,
  children,
  className,
}: {
  label: ReactNode;
  htmlFor?: string;
  labelId?: string;
  info?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "grid min-h-8 grid-cols-[96px_minmax(0,1fr)] items-center gap-x-3",
        className,
      )}
    >
      <div className="flex min-w-0 items-center gap-1">
        <Label
          htmlFor={htmlFor}
          id={labelId}
          className="truncate text-xs font-normal text-muted-foreground"
        >
          {label}
        </Label>
        {info && (
          <InfoTip label={typeof label === "string" ? label : undefined}>
            {info}
          </InfoTip>
        )}
      </div>
      <div className="flex min-w-0 items-center gap-2">{children}</div>
    </div>
  );
}

/** Slider with an exact number box and an optional reset to default. */
export function SliderField({
  label,
  value,
  min,
  max,
  step,
  onChange,
  disabled,
  defaultValue,
  info,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onChange: (value: number) => void;
  disabled?: boolean;
  /** Shows a reset button while the value differs from this. */
  defaultValue?: number;
  info?: ReactNode;
}) {
  const id = useId();
  const decimals = decimalsFor(step);
  return (
    <FieldRow label={label} htmlFor={id} info={info}>
      <Slider
        aria-label={label}
        value={[value]}
        min={min}
        max={max}
        step={step}
        disabled={disabled}
        onValueChange={([next]) => onChange(next)}
      />
      <NumberInput
        id={id}
        className="h-7 w-14 shrink-0 px-1.5 text-right font-mono text-xs tabular-nums"
        value={value}
        min={min}
        max={max}
        step={step}
        decimals={decimals}
        disabled={disabled}
        onValueChange={onChange}
      />
      {defaultValue != null && (
        <ResetButton
          label={label}
          visible={!disabled && Math.abs(value - defaultValue) > 1e-9}
          onReset={() => onChange(defaultValue)}
        />
      )}
    </FieldRow>
  );
}

/**
 * A switch row. `info` goes in a tooltip; `note` is a short visible line for
 * things the user must see (e.g. why the switch is disabled).
 */
export function SwitchField({
  label,
  info,
  note,
  checked,
  onChange,
  disabled,
}: {
  label: string;
  info?: ReactNode;
  note?: ReactNode;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <div className="grid gap-1">
      <div className="flex min-h-8 items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-1">
          <Label htmlFor={id} className="truncate text-xs text-foreground">
            {label}
          </Label>
          {info && <InfoTip label={label}>{info}</InfoTip>}
        </div>
        <Switch
          id={id}
          checked={checked}
          onCheckedChange={onChange}
          disabled={disabled}
        />
      </div>
      {note && <FieldHint>{note}</FieldHint>}
    </div>
  );
}

export function FieldHint({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <p
      className={cn(
        "text-[11px] leading-snug text-muted-foreground",
        className,
      )}
    >
      {children}
    </p>
  );
}
