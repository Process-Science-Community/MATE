"use client";

import Link from "next/link";
import { Lock } from "lucide-react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/empty-state";

/** What someone without the administrator role sees under /admin. */
export function AdminOnly() {
  return (
    <EmptyState
      icon={Lock}
      title="This area is for administrators"
      description="Your account does not have the administrator role. If you need it, ask the people who run this platform."
      primaryAction={
        <Button asChild className="cursor-pointer">
          <Link href="/processes">Back to processes</Link>
        </Button>
      }
    />
  );
}
