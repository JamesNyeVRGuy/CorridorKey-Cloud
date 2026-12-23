"use client";

import { useId } from "react";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import type { OutputConfig } from "@/lib/api";
import { FieldRow } from "./fields";
import InspectorSection from "./InspectorSection";
import type { OutputSectionProps } from "./types";

const PASSES = [
  { key: "fg", label: "Foreground" },
  { key: "matte", label: "Matte" },
  { key: "comp", label: "Comp" },
  { key: "processed", label: "Processed" },
] as const;

type PassKey = (typeof PASSES)[number]["key"];

export default function OutputSection({
  params,
  onChange,
  outputConfig,
  onOutputConfigChange,
}: OutputSectionProps) {
  const depthId = useId();
  const enabled = (key: PassKey) => outputConfig[`${key}_enabled`];
  const format = (key: PassKey) => outputConfig[`${key}_format`];
  const set = (patch: Partial<OutputConfig>) =>
    onOutputConfigChange({ ...outputConfig, ...patch });

  const enabledCount = PASSES.filter((p) => enabled(p.key)).length;
  const usesExr = PASSES.some((p) => enabled(p.key) && format(p.key) === "exr");

  return (
    <InspectorSection
      value="output"
      tour="clip-output-config"
      title="Output"
      summary={`${enabledCount} of ${PASSES.length} passes`}
    >
      <div className="grid gap-0.5">
        {PASSES.map((pass) => {
          const switchId = `output-${pass.key}`;
          return (
            <div key={pass.key} className="flex h-8 items-center gap-2">
              <Label
                htmlFor={switchId}
                className="flex-1 truncate text-xs text-foreground"
              >
                {pass.label}
              </Label>
              <Select
                value={format(pass.key)}
                disabled={!enabled(pass.key)}
                onValueChange={(value) =>
                  set({ [`${pass.key}_format`]: value })
                }
              >
                <SelectTrigger
                  size="sm"
                  className="h-7 w-[80px] px-2.5 text-xs"
                  aria-label={`${pass.label} format`}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="exr">EXR</SelectItem>
                  <SelectItem value="png">PNG</SelectItem>
                </SelectContent>
              </Select>
              <Switch
                id={switchId}
                checked={enabled(pass.key)}
                onCheckedChange={(checked) =>
                  set({ [`${pass.key}_enabled`]: checked })
                }
              />
            </div>
          );
        })}
      </div>
      {usesExr && (
        <FieldRow
          label="EXR depth"
          labelId={depthId}
          info="Half (16-bit float) is plenty for mattes and comps; Float (32-bit) keeps full precision at twice the size."
        >
          <ToggleGroup
            type="single"
            className="flex-1"
            aria-labelledby={depthId}
            value={params.exr_depth}
            onValueChange={(value) => {
              if (value) onChange({ exr_depth: value as "half" | "float" });
            }}
          >
            <ToggleGroupItem value="half">Half</ToggleGroupItem>
            <ToggleGroupItem value="float">Float</ToggleGroupItem>
          </ToggleGroup>
        </FieldRow>
      )}
    </InspectorSection>
  );
}
