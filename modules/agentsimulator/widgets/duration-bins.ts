const HOURS = { m: 1 / 60, h: 1, d: 24 };

/** The bins of a cycle-time histogram, labelled in one unit for the whole axis: "0–0.1 d", "2–2.1 d".
 * The simulation labels each edge in the unit that fits it ("47.1h-2.1d"), also in stored results. */
export function oneUnit<T extends { label: string }>(bins: T[]): T[] {
  const edges = bins.map((b) =>
    b.label.split("-").map((e) => parseFloat(e) * HOURS[e.slice(-1) as keyof typeof HOURS]),
  );
  if (!edges.length || edges.some((e) => e.length !== 2 || e.some(Number.isNaN))) return bins;
  // All bins are equally wide, but the last reaches to the longest case and decides nothing.
  const top = edges[edges.length - 1][0];
  const unit = top < 3 ? "min" : top < 48 ? "h" : "d";
  const per = { min: HOURS.m, h: HOURS.h, d: HOURS.d }[unit];
  const digits = unit === "min" || top / per >= 100 ? 0 : 1;
  const text = (h: number) => String(Number((h / per).toFixed(digits)));
  return bins.map((b, i) => ({ ...b, label: `${text(edges[i][0])}–${text(edges[i][1])} ${unit}` }));
}
