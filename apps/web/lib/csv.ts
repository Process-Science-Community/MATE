/** One CSV column: its header and how to read a row's value. */
export interface CsvColumn<Row> {
  header: string;
  value: (row: Row) => unknown;
}

function cell(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  let text =
    typeof value === "string"
      ? value
      : Array.isArray(value) && value.every((v) => v === null || typeof v !== "object")
        ? value.map((v) => String(v ?? "")).join(" → ")
        : JSON.stringify(value);
  // Spreadsheets run text that starts like this as a formula, and names come from files
  // other people made. Plain numbers ("-5") stay numbers.
  if (/^[=+\-@\t\r]/.test(text) && Number.isNaN(Number(text))) text = `'${text}`;
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

/** RFC 4180 text: raw values (seconds, fractions, ISO dates), so a script can read it. */
export function toCsv<Row>(columns: CsvColumn<Row>[], rows: Row[]): string {
  const lines = [columns.map((c) => cell(c.header))];
  for (const row of rows) lines.push(columns.map((c) => cell(c.value(row))));
  return lines.map((line) => line.join(",")).join("\r\n") + "\r\n";
}
