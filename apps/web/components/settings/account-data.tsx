"use client";

import { useState } from "react";
import { Download, Loader2 } from "lucide-react";
import { toast } from "sonner";

import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  useAccountSummary,
  useDeleteAccount,
  useExportAccount,
  type AccountSummary,
  type DeleteAccountResponse,
} from "@/lib/account-queries";
import { toastError } from "@/lib/toast";

/** Settings → Privacy: take all data along, and delete the account. */
export function AccountDataCard() {
  const exportData = useExportAccount();

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Your account</CardTitle>
      </CardHeader>
      <CardContent className="space-y-6 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="max-w-xl space-y-0.5">
            <p className="font-medium">Export all my data</p>
            <p className="text-xs text-muted-foreground">
              A zip with your process logs, results, dashboards, settings, modules you uploaded and
              usage records. Keys and passwords are left out.
            </p>
          </div>
          <Button
            variant="outline"
            size="sm"
            className="cursor-pointer gap-1.5"
            disabled={exportData.isPending}
            onClick={() =>
              exportData.mutate(undefined, {
                onSuccess: () => toast.success("Your export is being downloaded."),
                onError: (err) => toastError(`Export failed: ${(err as Error).message}`),
              })
            }
          >
            {exportData.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
            Export
          </Button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-6">
          <div className="max-w-xl space-y-0.5">
            <p className="font-medium">Delete my account</p>
            <p className="text-xs text-muted-foreground">
              Removes your account and everything in it from this server. This cannot be undone.
            </p>
          </div>
          <DeleteAccountDialog />
        </div>
      </CardContent>
    </Card>
  );
}

function DeleteAccountDialog() {
  const [open, setOpen] = useState(false);
  const [typed, setTyped] = useState("");
  const [done, setDone] = useState<DeleteAccountResponse | null>(null);
  const summary = useAccountSummary({ enabled: open && !done });
  const remove = useDeleteAccount();

  if (done) {
    return (
      <AlertDialog open>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Your account is deleted</AlertDialogTitle>
            <AlertDialogDescription>
              {done.sign_in_account_removed
                ? "Your sign-in account was removed too."
                : "Your sign-in account belongs to the sign-in service and still exists. If you sign in again, a new, empty MATE account is created."}
              {done.files_pending &&
                " Some files could not be removed yet; the server tries again every day."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <Button asChild>
              <a href="/logout">Sign out</a>
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    );
  }

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        if (remove.isPending) return;
        setOpen(next);
        setTyped("");
      }}
    >
      <AlertDialogTrigger asChild>
        <Button variant="destructive" size="sm" className="cursor-pointer">
          Delete account
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete your account?</AlertDialogTitle>
          <AlertDialogDescription>
            Everything below is deleted at once and cannot be restored. Export your data first if
            you want to keep it.
          </AlertDialogDescription>
        </AlertDialogHeader>
        {summary.data ? (
          <Consequences summary={summary.data} />
        ) : summary.isError ? (
          <p className="text-sm text-destructive">Could not load what would be deleted.</p>
        ) : (
          <Skeleton className="h-24 w-full" />
        )}
        {summary.data?.can_delete && (
          <div className="space-y-1.5">
            <Label htmlFor="confirm-delete">Type DELETE to confirm</Label>
            <Input
              id="confirm-delete"
              autoComplete="off"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              disabled={remove.isPending}
            />
          </div>
        )}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={remove.isPending}>Cancel</AlertDialogCancel>
          <Button
            variant="destructive"
            className="cursor-pointer gap-2"
            disabled={!summary.data?.can_delete || typed.trim() !== "DELETE" || remove.isPending}
            onClick={() =>
              remove.mutate(undefined, {
                onSuccess: setDone,
                onError: (err) => toastError(`Nothing was deleted: ${(err as Error).message}`),
              })
            }
          >
            {remove.isPending && <Loader2 className="h-4 w-4 animate-spin" />}
            Delete everything
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

function count(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function Consequences({ summary }: { summary: AccountSummary }) {
  if (!summary.can_delete) {
    return (
      <p className="text-sm">
        This is a shared test account. Only an administrator can delete it.
      </p>
    );
  }
  return (
    <ul className="list-disc space-y-1 pl-4 text-sm">
      <li>
        {count(summary.event_logs, "process log")} with all results,{" "}
        {summary.dashboards > 0 &&
          `${count(summary.dashboards, "dashboard")} (also for people you shared them with), `}
        your settings, stored keys and usage records
      </li>
      {summary.running_jobs > 0 && (
        <li>{count(summary.running_jobs, "running job")} will be stopped</li>
      )}
      {summary.api_tokens > 0 && (
        <li>{count(summary.api_tokens, "API token")} will stop working</li>
      )}
      {summary.published_datasets + summary.approved_modules > 0 && (
        <li>
          {[
            summary.published_datasets > 0 && count(summary.published_datasets, "published dataset"),
            summary.approved_modules > 0 && count(summary.approved_modules, "approved module"),
          ]
            .filter(Boolean)
            .join(" and ")}{" "}
          <span className="font-medium">will stay</span>, no longer linked to your account. A name
          you wrote into the description stays as well, so change it first if you do not want that.
        </li>
      )}
      {summary.is_admin && (
        <li>You are an administrator. Make sure that somebody else is one, too.</li>
      )}
      {!summary.sign_in_account_removed && (
        <li>Your sign-in account is managed by the sign-in service and is not deleted here.</li>
      )}
    </ul>
  );
}
