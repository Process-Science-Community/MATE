/**
 * Lints apps/web and, with modules/ as the working directory, the module panels
 * (`pnpm lint` does both; `make ci-web` runs it). Next's own rule set: React hooks,
 * accessibility and Next.js mistakes. Style is not linted.
 */
import { FlatCompat } from "@eslint/eslintrc";

// File patterns resolve against the directory being linted, packages against apps/web.
const compat = new FlatCompat({
  baseDirectory: process.cwd(),
  resolvePluginsRelativeTo: import.meta.dirname,
});

const config = [
  {
    ignores: [
      ".next/**",
      "next-env.d.ts",
      "public/**",
      "lib/api-types.ts",
      "**/.dist/**",
      "**/.venv/**",
      "**/node_modules/**",
    ],
  },
  ...compat.extends("next/core-web-vitals"),
  {
    settings: { next: { rootDir: import.meta.dirname } },
    // Straight quotes in text render fine; the rule only fires on prose.
    rules: { "react/no-unescaped-entities": "off" },
  },
];

export default config;
