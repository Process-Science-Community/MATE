"use client";

/**
 * DOM introspection for the UI log (Abb & Rehse reference model).
 *
 * Every interaction is described as an action on a *target object* inside a UI hierarchy:
 * the element, its enclosing groups, the application. What is recorded is the kind of
 * element and where it sits, never what it shows or holds: no text, label, title, dom id,
 * class, value or length. On this platform nearly every text is somebody's data (activity,
 * case and file names, chat drafts).
 *
 * The server applies the same rules again (`services/usage_sanitizer.py`), so this file is
 * what keeps content from leaving the browser, not the only thing that keeps it out of the
 * log.
 */

import { ELEMENT_NAMES, PATH_SEGMENTS } from "@/lib/analytics/vocabulary";

export interface TargetInfo {
  tag: string;
  role?: string;
  type?: string;
  /** A name the app gave the element (`data-track-name`, `data-tour`). */
  name?: string;
}

export interface UiGroupInfo {
  kind: string;
  name?: string;
}

const GROUP_MAX_DEPTH = 6;
const PATH_MAX_DEPTH = 12;

// Semantic containers that count as UI groups, innermost first. Mirrors the
// paper's ui_group component: dialogs, forms, navigation, landmarks, tables.
const GROUP_SELECTOR = [
  "dialog",
  "[role='dialog']",
  "[role='alertdialog']",
  "[role='menu']",
  "form",
  "nav",
  "aside",
  "header",
  "footer",
  "main",
  "table",
  "section",
  "[data-ui-group]",
  "[data-tour]",
].join(",");

/** Where the element sits in the page: tag names and positions, nothing else. */
export function structurePath(el: Element): string {
  const parts: string[] = [];
  let node: Element | null = el;
  while (node && node !== document.documentElement && parts.length < PATH_MAX_DEPTH) {
    const current: Element = node;
    let part = current.tagName.toLowerCase();
    const parent: Element | null = current.parentElement;
    const siblings = parent
      ? Array.from(parent.children).filter((c) => c.tagName === current.tagName)
      : [];
    if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(current) + 1})`;
    parts.unshift(part);
    node = parent;
  }
  return parts.join(">");
}

function givenName(el: Element): string | undefined {
  for (const attribute of ["data-track-name", "data-tour", "data-ui-group"]) {
    const value = el.getAttribute(attribute);
    if (value && ELEMENT_NAMES.has(value)) return value;
  }
  return undefined;
}

/** What kind of element it is (paper: ui_element). */
export function elementTarget(el: HTMLElement): TargetInfo {
  return {
    tag: el.tagName.toLowerCase(),
    role: el.getAttribute("role") ?? undefined,
    type: el instanceof HTMLInputElement ? el.type : undefined,
    name: givenName(el),
  };
}

/** Yes/no facts about the element (paper: ui_element.current_state), never its value. */
export function elementState(el: HTMLElement): Record<string, boolean> | null {
  const state: Record<string, boolean> = {};
  if (el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio")) {
    state.checked = el.checked;
  }
  if ((el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) && el.readOnly) {
    state.readonly = true;
  }
  for (const key of ["expanded", "selected", "checked"] as const) {
    const value = el.getAttribute(`aria-${key}`);
    if (value != null) state[key] = value === "true";
  }
  if ((el as HTMLButtonElement).disabled === true) state.disabled = true;
  return Object.keys(state).length ? state : null;
}

/** Ancestor UI-group chain, innermost first (paper: nested ui_groups). */
export function uiGroups(el: Element): UiGroupInfo[] {
  const groups: UiGroupInfo[] = [];
  let node: Element | null = el.closest(GROUP_SELECTOR);
  while (node && groups.length < GROUP_MAX_DEPTH) {
    groups.push({
      kind: node.getAttribute("role") || node.tagName.toLowerCase(),
      name: givenName(node),
    });
    node = node.parentElement?.closest(GROUP_SELECTOR) ?? null;
  }
  return groups;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const MODULE_ID = /^[a-z][a-z0-9_.-]{0,63}$/;

/** A page address without query and with `*` for every part that is somebody's word. */
export function pagePath(pathname: string): string {
  const out: string[] = [];
  for (const segment of pathname.split(/[?#]/, 1)[0].split("/").filter(Boolean).slice(0, 10)) {
    const before = out[out.length - 1];
    const known =
      PATH_SEGMENTS.has(segment) ||
      UUID.test(segment) ||
      /^\d{1,12}$/.test(segment) ||
      ((before === "modules" || before === "studio") && MODULE_ID.test(segment));
    out.push(known ? segment : "*");
  }
  return `/${out.join("/")}`;
}

/** Keys that write no character. */
const NAMED_KEYS = new Set([
  "Escape",
  "Enter",
  "Tab",
  "Delete",
  ...Array.from({ length: 12 }, (_, i) => `F${i + 1}`),
]);

/**
 * A shortcut, or null for everything that could be typing: a lone character, and one with
 * Alt (AltGr writes "@", "€" or "ł").
 */
export function shortcut(e: KeyboardEvent): string | null {
  const named = NAMED_KEYS.has(e.key);
  const isShortcut = e.key.length === 1 && (e.ctrlKey || e.metaKey) && !e.altKey;
  if (!named && !isShortcut) return null;
  return (
    (e.ctrlKey ? "Ctrl+" : "") +
    (e.metaKey ? "Meta+" : "") +
    (e.altKey ? "Alt+" : "") +
    (e.shiftKey ? "Shift+" : "") +
    (named ? e.key : e.key.toUpperCase())
  );
}
