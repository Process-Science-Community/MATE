/** Colours for calendar time, 0 = first period, 1 = last. */
const STOPS = {
  viridis: ["#440154", "#3b528b", "#21918c", "#5ec962", "#fde725"],
  plasma: ["#0d0887", "#7e03a8", "#cc4778", "#f89540", "#f0f921"],
  blues: ["#deebf7", "#9ecae1", "#4292c6", "#08519c", "#08306b"],
};

export type Palette = "original" | keyof typeof STOPS;

export const PALETTES: { value: Palette; label: string }[] = [
  { value: "original", label: "Blue–orange" },
  { value: "viridis", label: "Viridis" },
  { value: "plasma", label: "Plasma" },
  { value: "blues", label: "Blues" },
];

export function timeColor(palette: Palette, fraction: number): string {
  const t = Math.max(0, Math.min(1, fraction));
  if (palette === "original") return `hsl(${225 - 190 * t} 65% 45%)`;
  const stops = STOPS[palette];
  const index = Math.min(stops.length - 2, Math.floor(t * (stops.length - 1)));
  const weight = t * (stops.length - 1) - index;
  const channels = [1, 3, 5].map((offset) => {
    const start = parseInt(stops[index].slice(offset, offset + 2), 16);
    const end = parseInt(stops[index + 1].slice(offset, offset + 2), 16);
    return Math.round(start + weight * (end - start));
  });
  return `rgb(${channels.join(", ")})`;
}
