"use client";

import Link from "next/link";
import { TriangleAlert } from "lucide-react";

import { usePrivacyStatus } from "@/lib/account-queries";

/** On every admin page until the instance is ready for real users: the legal pages name an
 *  operator, keys can be encrypted, and the clean-up works. */
export function PrivacyWarning() {
  const { data } = usePrivacyStatus();
  if (!data) return null;

  const problems = [
    data.missing_operator_fields.length > 0 && (
      <li key="operator">
        The{" "}
        <Link href="/legal/imprint" className="underline underline-offset-4">
          Impressum
        </Link>{" "}
        and the{" "}
        <Link href="/legal/privacy" className="underline underline-offset-4">
          privacy policy
        </Link>{" "}
        are incomplete. Set {data.missing_operator_fields.join(", ")} in the server&apos;s .env.
      </li>
    ),
    data.encryption_key_missing && (
      <li key="key">
        No AI keys or module passwords can be saved, and ones saved earlier are not encrypted. Set
        SECRETS_ENCRYPTION_KEY.
      </li>
    ),
    data.clean_up_failed.length > 0 && (
      <li key="cleanup">
        The daily clean-up failed for: {data.clean_up_failed.join(", ")}. See the API log.
      </li>
    ),
  ].filter(Boolean);
  if (problems.length === 0) return null;

  return (
    <div
      role="status"
      className="mb-6 flex items-start gap-2.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm"
    >
      <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
      <div className="space-y-1">
        <p className="font-medium">Data protection is not fully set up</p>
        <ul className="list-disc space-y-1 pl-4 text-muted-foreground">{problems}</ul>
      </div>
    </div>
  );
}
