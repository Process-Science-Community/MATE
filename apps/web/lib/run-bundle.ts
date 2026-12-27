/**
 * Runs a module's CommonJS bundle and returns what it exports.
 *
 * As a script element with the page's nonce, not `new Function`: that would need
 * 'unsafe-eval' in the Content Security Policy, which opens eval to every script on the
 * page. An inline script runs synchronously when it is inserted.
 */
type Factory = (
  module: { exports: Record<string, unknown> },
  exports: Record<string, unknown>,
  require: (id: string) => unknown,
) => void;

const SLOT = "__mateBundle";

/** Browsers hide the attribute from selectors' values, but not the property. */
function pageNonce(): string {
  return document.querySelector<HTMLScriptElement>("script[nonce]")?.nonce ?? "";
}

export function runBundle(
  source: string,
  require: (id: string) => unknown,
): Record<string, unknown> {
  const slots = window as unknown as Record<string, Factory | undefined>;
  const script = document.createElement("script");
  script.nonce = pageNonce();
  // A function body, so a bundle's top-level `var` does not become a global.
  script.textContent = `window.${SLOT} = function (module, exports, require) {${source}\n};`;
  document.head.append(script);
  script.remove();
  const factory = slots[SLOT];
  delete slots[SLOT];
  if (!factory) throw new Error("The bundle is not valid JavaScript.");
  const module = { exports: {} as Record<string, unknown> };
  factory(module, module.exports, require);
  return module.exports;
}
