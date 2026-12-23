"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { readInspectorState, updateInspectorState } from "@/lib/inspectorState";
import { toast } from "@/lib/stores/toasts";
import type { InferenceParams, OutputConfig, Preset } from "@/lib/api";
import { Pencil, Plus, Star, Trash2 } from "lucide-react";
import ConfirmDialog from "@/components/ConfirmDialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

interface PresetSelectorProps {
  onApply: (params: InferenceParams, outputConfig: OutputConfig) => void;
  currentParams: InferenceParams;
  currentOutputConfig: OutputConfig;
  allowSetDefault?: boolean;
  rememberSelection?: boolean;
}

export default function PresetSelector({
  onApply,
  currentParams,
  currentOutputConfig,
  allowSetDefault = false,
  rememberSelection = false,
}: PresetSelectorProps) {
  const [presets, setPresets] = useState<Preset[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<Preset | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editing, setEditing] = useState(false);
  const [settingDefault, setSettingDefault] = useState(false);
  const [showSaveDialog, setShowSaveDialog] = useState(false);
  const [showEditDialog, setShowEditDialog] = useState(false);
  const [saveName, setSaveName] = useState("");
  const [saveDesc, setSaveDesc] = useState("");
  const [editName, setEditName] = useState("");
  const [editDesc, setEditDesc] = useState("");
  const [error, setError] = useState<string | null>(null);

  // loadPresets must not depend on onApply's identity (parents typically pass
  // an inline function), so keep the latest callback in a ref.
  const onApplyRef = useRef(onApply);
  useEffect(() => {
    onApplyRef.current = onApply;
  }, [onApply]);

  const loadPresets = useCallback(async () => {
    setLoading(true);
    let nextSelectedId = "";
    try {
      const rememberedId = rememberSelection
        ? readInspectorState().presetId
        : undefined;
      const res = await api.presets.list();
      setPresets(res.presets);

      const remembered = rememberedId
        ? res.presets.find((p) => p.id === rememberedId)
        : undefined;
      if (remembered) {
        nextSelectedId = remembered.id;
        onApplyRef.current(
          { ...remembered.params },
          { ...remembered.output_config },
        );
      } else {
        if (rememberSelection && rememberedId) {
          updateInspectorState({ presetId: null });
        }
        const def = res.presets.find((p) => p.is_default);
        if (def) {
          nextSelectedId = def.id;
          onApplyRef.current({ ...def.params }, { ...def.output_config });
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      // Batch loading=false and selectedId together so the <select> is
      // created with its <option> children already present in the same
      // commit (React 18+ batches updates in async continuations).
      setLoading(false);
      if (nextSelectedId) setSelectedId(nextSelectedId);
    }
  }, [rememberSelection]);

  useEffect(() => {
    void loadPresets();
  }, [loadPresets]);

  function applyPreset() {
    const preset = presets.find((p) => p.id === selectedId);
    if (!preset) {
      toast.warning("Preset no longer exists — refreshing list.");
      if (rememberSelection && readInspectorState().presetId === selectedId) {
        updateInspectorState({ presetId: null });
      }
      setSelectedId("");
      void loadPresets();
      return;
    }
    onApplyRef.current({ ...preset.params }, { ...preset.output_config });
    if (rememberSelection) {
      updateInspectorState({ presetId: preset.id });
    }
  }

  async function saveAsPreset() {
    if (!saveName.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const created = await api.presets.create({
        name: saveName.trim(),
        description: saveDesc.trim(),
        params: {
          ...currentParams,
          frame_start: null,
          frame_end: null,
          alpha_hint: undefined,
        },
        output_config: currentOutputConfig,
      });
      setPresets((prev) => [...prev, created]);
      setSelectedId(created.id);
      if (rememberSelection) {
        updateInspectorState({ presetId: created.id });
      }
      setShowSaveDialog(false);
      setSaveName("");
      setSaveDesc("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }

  async function editPreset() {
    if (!editName.trim() || !selectedId) return;
    setEditing(true);
    setError(null);
    try {
      const updated = await api.presets.update(selectedId, {
        name: editName.trim(),
        description: editDesc.trim(),
      });
      setPresets((prev) =>
        prev.map((p) => (p.id === updated.id ? updated : p)),
      );
      setShowEditDialog(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setEditing(false);
    }
  }

  async function setDefault(id: string) {
    setSettingDefault(true);
    setError(null);
    try {
      await api.presets.update(id, { is_default: true });
      // Update local list: clear all is_default, set the chosen one, re-sort
      setPresets((prev) =>
        prev
          .map((p) => ({ ...p, is_default: p.id === id }))
          .sort((a, b) =>
            a.is_default === b.is_default
              ? a.name.localeCompare(b.name)
              : a.is_default
                ? -1
                : 1,
          ),
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSettingDefault(false);
    }
  }

  async function deletePreset(id: string) {
    try {
      await api.presets.delete(id);
      setPresets((prev) => prev.filter((p) => p.id !== id));
      if (rememberSelection && readInspectorState().presetId === id) {
        updateInspectorState({ presetId: null });
      }
      if (selectedId === id) {
        setSelectedId("");
        setShowEditDialog(false);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const selected = presets.find((p) => p.id === selectedId);

  return (
    <div className="grid gap-3">
      <div className="flex gap-2">
        {loading ? (
          <div
            className="h-9 flex-1 animate-pulse rounded-md bg-white/5"
            aria-label="Loading presets"
          />
        ) : (
          <Select value={selectedId} onValueChange={setSelectedId}>
            <SelectTrigger className="min-w-0 flex-1" aria-label="Preset">
              <SelectValue
                placeholder={
                  presets.length ? "Choose a preset" : "No presets yet"
                }
              />
            </SelectTrigger>
            <SelectContent>
              {presets.map((preset) => (
                <SelectItem key={preset.id} value={preset.id}>
                  {preset.is_default ? `${preset.name} (default)` : preset.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <Button
          type="button"
          variant="secondary"
          onClick={applyPreset}
          disabled={!selectedId || loading}
        >
          Load
        </Button>
      </div>

      {selected &&
        (showEditDialog ? (
          <PresetNameForm
            name={editName}
            description={editDesc}
            onNameChange={setEditName}
            onDescriptionChange={setEditDesc}
            busy={editing}
            onSave={editPreset}
            onCancel={() => setShowEditDialog(false)}
          />
        ) : (
          <>
            {selected.description && (
              <p className="text-xs text-muted-foreground">
                {selected.description}
              </p>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => {
                  setEditName(selected.name);
                  setEditDesc(selected.description);
                  setShowEditDialog(true);
                }}
              >
                <Pencil aria-hidden="true" />
                Rename
              </Button>
              {selected.is_default ? (
                <span className="inline-flex h-8 items-center gap-1.5 px-2 text-xs text-primary">
                  <Star className="size-3.5 fill-current" aria-hidden="true" />
                  Default
                </span>
              ) : allowSetDefault ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => void setDefault(selected.id)}
                  disabled={settingDefault}
                  title="Load this preset automatically when a page opens"
                >
                  <Star aria-hidden="true" />
                  Set default
                </Button>
              ) : null}
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="ml-auto text-destructive hover:bg-destructive/15 hover:text-destructive"
                onClick={() => setConfirmDelete(selected)}
              >
                <Trash2 aria-hidden="true" />
                Delete
              </Button>
            </div>
          </>
        ))}

      {showSaveDialog ? (
        <PresetNameForm
          name={saveName}
          description={saveDesc}
          onNameChange={setSaveName}
          onDescriptionChange={setSaveDesc}
          busy={saving}
          onSave={saveAsPreset}
          onCancel={() => setShowSaveDialog(false)}
        />
      ) : (
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="justify-self-start"
          onClick={() => setShowSaveDialog(true)}
        >
          <Plus aria-hidden="true" />
          Save current as preset
        </Button>
      )}

      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
      {confirmDelete && (
        <ConfirmDialog
          title={`Delete preset "${confirmDelete.name}"?`}
          body="This can't be undone."
          confirmLabel="Delete"
          danger
          onCancel={() => setConfirmDelete(null)}
          onConfirm={async () => {
            const id = confirmDelete.id;
            setConfirmDelete(null);
            await deletePreset(id);
          }}
        />
      )}
    </div>
  );
}

function PresetNameForm({
  name,
  description,
  onNameChange,
  onDescriptionChange,
  busy,
  onSave,
  onCancel,
}: {
  name: string;
  description: string;
  onNameChange: (value: string) => void;
  onDescriptionChange: (value: string) => void;
  busy: boolean;
  onSave: () => void;
  onCancel: () => void;
}) {
  return (
    <form
      className="grid gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        onSave();
      }}
    >
      <Input
        aria-label="Preset name"
        placeholder="Preset name"
        value={name}
        onChange={(e) => onNameChange(e.target.value)}
        maxLength={100}
        autoFocus
      />
      <Input
        aria-label="Preset description"
        placeholder="Description (optional)"
        value={description}
        onChange={(e) => onDescriptionChange(e.target.value)}
        maxLength={500}
      />
      <div className="flex justify-end gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" size="sm" disabled={busy || !name.trim()}>
          {busy ? "Saving…" : "Save"}
        </Button>
      </div>
    </form>
  );
}
