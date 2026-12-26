"use client";

import { useState } from "react";
import { toast } from "sonner";

import { ActionButton } from "@/components/ui/action-button";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { schemaDefaults, splitByScope, type ConfigSchema } from "@/components/schema-form/types";
import {
  useDatasetModuleConfig,
  useModuleManifest,
  useModules,
  useUpdateDatasetModuleConfig,
} from "@/lib/queries";
import { toastError } from "@/lib/toast";

import { SectionShell } from "./general-section";

/** Per-log analysis settings of every enabled module that declares any
 *  (`ui.scope: "dataset"` fields). Values not set here fall back to the owner's
 *  defaults from the module's settings page. */
export function ModuleSettingsSection({ logId }: { logId: string }) {
  const { data: modules } = useModules(logId);
  const withSettings = (modules ?? []).filter((m) => m.enabled && m.has_dataset_settings);
  if (withSettings.length === 0) return null;
  return (
    <SectionShell
      title="Module settings"
      description="Analysis settings for this event log only. Anything not changed here uses the defaults from each module's settings page. Saving recomputes the results a module computes on its own; for the others the new value applies from their next run."
    >
      <div className="max-w-2xl divide-y">
        {withSettings.map((m) => (
          <ModuleDatasetForm key={m.id} logId={logId} moduleId={m.id} name={m.name} />
        ))}
      </div>
    </SectionShell>
  );
}

function ModuleDatasetForm({
  logId,
  moduleId,
  name,
}: {
  logId: string;
  moduleId: string;
  name: string;
}) {
  const manifest = useModuleManifest(moduleId);
  const cfg = useDatasetModuleConfig(moduleId, logId);
  const update = useUpdateDatasetModuleConfig();
  const [edits, setEdits] = useState<Record<string, unknown>>({});

  if (!manifest.data || !cfg.data) {
    return <Skeleton className="my-3 h-16 w-full" />;
  }
  const schema = splitByScope(manifest.data.config_schema as ConfigSchema | null).dataset;
  const { config, overrides, editable, locked } = cfg.data;
  const readOnly = !editable || locked;
  const dirty = Object.keys(edits).length > 0;
  const customised = Object.keys(overrides).length > 0;
  const props = schema.properties ?? {};
  const overriddenKeys = Object.keys(overrides).filter((k) => k in props);

  const save = (changes: Record<string, unknown>, done: string) =>
    update.mutate(
      { moduleId, logId, changes },
      {
        onSuccess: () => {
          setEdits({});
          toast.success(done);
        },
        onError: (e) => toastError(`Could not save ${name} settings: ${e.message}`),
      },
    );

  return (
    <div className="space-y-3 py-4 first:pt-0 last:pb-0">
      <div className="flex items-center gap-2">
        <h3 className="text-sm font-medium">{name}</h3>
        {customised && <Badge variant="secondary">Custom for this log</Badge>}
        {locked && <Badge variant="outline">Set by administrator</Badge>}
      </div>
      <SchemaForm
        schema={schema}
        values={{ ...schemaDefaults(schema), ...config, ...edits }}
        onChange={(k, v) => setEdits((prev) => ({ ...prev, [k]: v }))}
        disabled={readOnly}
        density="compact"
      />
      {overriddenKeys.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
          <span>Set for this log:</span>
          {overriddenKeys.map((k) => (
            <Badge key={k} variant="secondary" className="gap-1 font-normal">
              {props[k]?.title ?? k}
              {!readOnly && !dirty && (
                <button
                  type="button"
                  className="cursor-pointer underline-offset-2 hover:underline disabled:opacity-50"
                  disabled={update.isPending}
                  aria-label={`Reset ${props[k]?.title ?? k} to the default`}
                  onClick={() => save({ [k]: null }, `${props[k]?.title ?? k}: back to default`)}
                >
                  reset
                </button>
              )}
            </Badge>
          ))}
        </div>
      )}
      {!editable && !locked && (
        <p className="text-xs text-muted-foreground">
          Only the owner of this event log can change these settings.
        </p>
      )}
      {!readOnly && (
        <div className="flex justify-end gap-2">
          {dirty && (
            <Button size="sm" variant="ghost" onClick={() => setEdits({})}>
              Discard
            </Button>
          )}
          {customised && !dirty && (
            <Button
              size="sm"
              variant="ghost"
              disabled={update.isPending}
              onClick={() =>
                save(
                  Object.fromEntries(Object.keys(overrides).map((k) => [k, null])),
                  `${name}: back to defaults`,
                )
              }
            >
              Reset to defaults
            </Button>
          )}
          <ActionButton
            size="sm"
            disabled={!dirty}
            isPending={update.isPending}
            onClick={() => save(edits, `${name} settings saved`)}
            className="cursor-pointer"
          >
            Save
          </ActionButton>
        </div>
      )}
    </div>
  );
}
