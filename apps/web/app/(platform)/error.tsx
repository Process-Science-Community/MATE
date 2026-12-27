"use client";

import { SegmentError } from "@/components/segment-error";

/** Settings, admin, profile and every other section without a boundary of its own. */
export default function PlatformError(props: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return <SegmentError {...props} />;
}
