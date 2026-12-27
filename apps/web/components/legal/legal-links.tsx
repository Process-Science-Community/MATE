import Link from "next/link";

import { cn } from "@/lib/cn";

/** Impressum and privacy policy: on the login page and at the foot of the app. */
export function LegalLinks({ className }: { className?: string }) {
  return (
    <nav aria-label="Legal" className={cn("flex gap-3 text-xs text-muted-foreground", className)}>
      <Link href="/legal/privacy" className="underline-offset-4 hover:underline">
        Privacy
      </Link>
      <Link href="/legal/imprint" className="underline-offset-4 hover:underline">
        Impressum
      </Link>
    </nav>
  );
}
