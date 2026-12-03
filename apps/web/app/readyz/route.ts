// Readiness probe: 200 after instrumentation registered and until SIGTERM.
import { readyzResponse } from "@/lib/lifecycle";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export function GET(): Response {
  return readyzResponse();
}
