/**
 * Draw a React Flow graph, whole and at a readable size, into a PNG.
 *
 * The graph is copied with its computed styles into an SVG `foreignObject`, which the
 * browser itself then paints. Loaded on demand by the canvas toolbar.
 */

const PADDING = 40;
/** Twice the size on screen for print, but never more than browsers can hold. */
const SCALE = 2;
const MAX_SIDE_PX = 8_000;

const STYLES = [
  "align-content", "align-items", "align-self", "background-color", "background-image",
  "border-bottom", "border-bottom-left-radius", "border-bottom-right-radius", "border-left",
  "border-right", "border-top", "border-top-left-radius", "border-top-right-radius", "bottom",
  "box-shadow", "box-sizing", "color", "column-gap", "display", "dominant-baseline", "fill",
  "fill-opacity", "flex-basis", "flex-direction", "flex-grow", "flex-shrink", "flex-wrap",
  "font-family", "font-feature-settings", "font-size", "font-style", "font-variant-numeric",
  "font-weight", "gap", "grid-template-columns", "grid-template-rows", "height",
  "justify-content", "left", "letter-spacing", "line-height", "margin-bottom", "margin-left",
  "margin-right", "margin-top", "marker-end", "marker-start", "max-width", "min-width",
  "opacity", "overflow-x", "overflow-y", "overflow-wrap", "padding-bottom", "padding-left",
  "padding-right", "padding-top", "position", "right", "row-gap", "stroke", "stroke-dasharray",
  "stroke-linecap", "stroke-linejoin", "stroke-opacity", "stroke-width", "text-align",
  "text-anchor", "text-decoration-line", "text-overflow", "text-transform", "top", "transform",
  "transform-origin", "vertical-align", "visibility", "white-space", "width", "word-break",
  "z-index", "-webkit-box-orient", "-webkit-line-clamp",
];

function copyStyles(from: Element, to: Element): void {
  const computed = getComputedStyle(from);
  const css = STYLES.map((name) => `${name}:${computed.getPropertyValue(name)}`).join(";");
  to.setAttribute("style", css);
  to.removeAttribute("class");
  for (let i = 0; i < from.children.length; i++) {
    const a = from.children[i];
    const b = to.children[i];
    if (a && b) copyStyles(a, b);
  }
}

function toDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = () => reject(reader.error ?? new Error("Could not read the font."));
    reader.readAsDataURL(blob);
  });
}

/** An image may not load anything, so the web fonts in use travel inside it. */
async function fontRules(): Promise<string> {
  const key = (family: string, weight: string, range: string) =>
    `${family.replaceAll(/["']/g, "")}|${weight}|${range.replaceAll(/\s/g, "").toLowerCase()}`;
  const loaded = new Set(
    [...document.fonts]
      .filter((f) => f.status === "loaded")
      .map((f) => key(f.family, f.weight, f.unicodeRange)),
  );
  const rules: CSSFontFaceRule[] = [];
  for (const sheet of document.styleSheets) {
    try {
      for (const rule of sheet.cssRules) if (rule instanceof CSSFontFaceRule) rules.push(rule);
    } catch {
      // A sheet from another origin (a browser extension's) cannot be read.
    }
  }
  const inlined = await Promise.all(
    rules
      .filter(({ style }) =>
        loaded.has(
          key(
            style.getPropertyValue("font-family"),
            style.getPropertyValue("font-weight") || "400",
            style.getPropertyValue("unicode-range") || "U+0-10FFFF",
          ),
        ),
      )
      .map(async (rule) => {
        const source = /url\(["']?([^"')]+)/.exec(rule.style.getPropertyValue("src"))?.[1];
        if (!source) return "";
        const res = await fetch(new URL(source, rule.parentStyleSheet?.href ?? location.href));
        // Without its font the text is drawn in the system's, which is still readable.
        if (!res.ok) return "";
        return rule.cssText.replace(/src:[^;]+;/, `src:url(${await toDataUrl(await res.blob())});`);
      }),
  );
  return inlined.join("");
}

export async function graphToPng(
  viewport: HTMLElement,
  bounds: { x: number; y: number; width: number; height: number },
  background: string,
): Promise<Blob> {
  const width = Math.ceil(bounds.width + 2 * PADDING);
  const height = Math.ceil(bounds.height + 2 * PADDING);
  const scale = Math.min(SCALE, MAX_SIDE_PX / Math.max(width, height));

  const copy = viewport.cloneNode(true) as HTMLElement;
  copyStyles(viewport, copy);
  copy.style.transform = `translate(${PADDING - bounds.x}px, ${PADDING - bounds.y}px)`;
  copy.style.transformOrigin = "0 0";

  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("width", String(width * scale));
  svg.setAttribute("height", String(height * scale));
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const style = document.createElementNS(NS, "style");
  style.textContent = await fontRules();
  const holder = document.createElementNS(NS, "foreignObject");
  holder.setAttribute("width", "100%");
  holder.setAttribute("height", "100%");
  holder.append(copy);
  svg.append(style, holder);

  const image = new Image();
  image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(new XMLSerializer().serializeToString(svg))}`;
  await image.decode();

  const canvas = document.createElement("canvas");
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const context = canvas.getContext("2d");
  if (!context) throw new Error("This browser cannot draw images.");
  context.fillStyle = background;
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  const png = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
  if (!png) throw new Error("The image could not be written.");
  return png;
}
