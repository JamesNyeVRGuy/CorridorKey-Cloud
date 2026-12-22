"use client";

import { useId, useRef, useState } from "react";
import type { ComponentProps, ReactNode } from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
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
    if (next !== value) onValueChange(next);
  }

  return (
    <Input
      type="number"
      inputMode={decimals > 0 ? "decimal" : "numeric"}
      {...props}
      min={min}
      max={max}
      value={draft ?? String(normalize(value))}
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

/** A labelled slider with an exact numeric input beside it. */
export function SliderField({
  label,
  value,
  min,
  max,
  step,
  onChange,
  disabled,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onChange: (value: number) => void;
  disabled?: boolean;
}) {
  const id = useId();
  const decimals = decimalsFor(step);
  return (
    <div className="grid gap-2">
      <Label htmlFor={id}>{label}</Label>
      <div className="flex items-center gap-3">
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
          className="h-8 w-[72px] shrink-0 px-2 text-right font-mono text-xs tabular-nums"
          value={value}
          min={min}
          max={max}
          step={step}
          decimals={decimals}
          disabled={disabled}
          onValueChange={onChange}
        />
      </div>
    </div>
  );
}

/** A switch with its label (and optional one-line description) on the left. */
export function SwitchField({
  label,
  description,
  checked,
  onChange,
  disabled,
}: {
  label: string;
  description?: ReactNode;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <div className="flex items-start justify-between gap-4">
      <div className="grid gap-1">
        <Label htmlFor={id} className="text-foreground">
          {label}
        </Label>
        {description && (
          <p className="text-xs leading-snug text-muted-foreground">
            {description}
          </p>
        )}
      </div>
      <Switch
        id={id}
        checked={checked}
        onCheckedChange={onChange}
        disabled={disabled}
      />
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
    <p className={cn("text-xs leading-snug text-muted-foreground", className)}>
      {children}
    </p>
  );
}
