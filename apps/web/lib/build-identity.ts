/**
 * Build identity for next.config.ts (docs/k8s/ha/05-web.md, step W5).
 *
 * The image build passes the git SHA as NEXT_DEPLOYMENT_ID (spec 06 step I7).
 * A fixed build id makes rebuilding one commit produce byte-identical
 * .next/static; deploymentId tags asset URLs (?dpl=<sha>) and RSC fetches so a
 * client on an older release can be told apart during a rolling update. Unset
 * or empty (locally, or before I7): Next's defaults apply.
 *
 * The id is read once, when the config loads: `next build` itself assigns
 * `process.env.NEXT_DEPLOYMENT_ID = deploymentId || ""` before it calls
 * generateBuildId, so reading the env lazily there sees "" and writes an empty
 * BUILD_ID, which the server refuses to start with ("buildID is required").
 *
 * No framework or `@/` imports: next.config.ts loads this before any bundler.
 */
export interface BuildIdentity {
  deploymentId: string | undefined;
  generateBuildId: () => string | null;
}

export function buildIdentity(env: Record<string, string | undefined>): BuildIdentity {
  const id = env.NEXT_DEPLOYMENT_ID || undefined;
  return { deploymentId: id, generateBuildId: () => id ?? null };
}
