// Liveness and startup probe: always 200 with the build SHA. No DB, no api.
import { healthzResponse } from "@/lib/lifecycle";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export function GET(): Response {
  return healthzResponse();
}
