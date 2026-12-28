"use client";

import { Trash2 } from "lucide-react";
import { toast } from "sonner";

import { SelectField } from "@/components/module-panel";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";

import { useActivateModel, useDeleteModel } from "./queries";
import type { ModelInfo } from "./types";

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return kb < 1024 ? `${kb.toFixed(1)} KB` : `${(kb / 1024).toFixed(1)} MB`;
}

/** Picks the active reference model of this log, and deletes it. */
export function ModelField({
  logId,
  models,
  active,
  disabled,
}: {
  logId: string;
  models: ModelInfo[];
  active: string;
  disabled: boolean;
}) {
  const activate = useActivateModel(logId);
  const remove = useDeleteModel(logId);
  const busy = disabled || activate.isPending || remove.isPending;

  return (
    <div className="flex min-w-0 items-start gap-1">
      <SelectField
        label="Reference model"
        className="w-72"
        value={activate.isPending ? activate.variables : active}
        options={models.map((m) => ({
          value: m.name,
          label: `${m.name} · ${formatBytes(m.size_bytes)}`,
        }))}
        disabled={busy}
        onChange={(name) =>
          activate.mutate(name, {
            onError: (e) => toast.error(`Could not switch the model: ${e.message}`),
          })
        }
      />
      <AlertDialog>
        <AlertDialogTrigger asChild>
          <Button
            size="icon"
            variant="ghost"
            // Level with the select, below its label.
            className="mt-5.5 shrink-0 text-muted-foreground hover:text-destructive"
            disabled={busy}
            aria-label={`Delete ${active}`}
            title="Delete this model"
          >
            <Trash2 className="size-4" aria-hidden />
          </Button>
        </AlertDialogTrigger>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="break-all">
              Delete reference model “{active}”?
            </AlertDialogTitle>
            <AlertDialogDescription>
              The model is removed from this event log, and its conformance results are no longer
              shown. Uploading the same file again brings them back.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() =>
                // Not `mutate`'s callbacks: deleting the last model unmounts this field.
                void remove.mutateAsync(active).then(
                  () => toast.success(`Deleted “${active}”`),
                  (e: Error) => toast.error(`Could not delete the model: ${e.message}`),
                )
              }
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
