"""How a text export is written down: encoding, delimiter, and where the table starts.

A CSV file says none of this about itself. Excel in Germany writes Windows-1252 and semicolons,
"Unicode Text" is UTF-16 with tabs, and reports put a title above the header. The import wizard's
preview and the import itself both ask here, so what the user confirmed is what is imported.
"""

from __future__ import annotations

import codecs
import csv
import io
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

DELIMITERS = ",;\t|"

_CHUNK_BYTES = 1024 * 1024
_HEAD_BYTES = 256 * 1024
_HEAD_ROWS = 200
# A title block is short; a table that starts later than this is something else.
_MAX_TITLE_ROWS = 20

_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),  # before UTF-16, whose mark it starts with
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
# Windows, the "CSV (MS-DOS)" and the "CSV (Macintosh)" of Excel. First wins a tie.
_SINGLE_BYTE = ("cp1252", "cp850", "mac_roman")
_WESTERN_LETTERS = frozenset("äöüÄÖÜßéèêëàáâãåæçñóòôõøíìîïúùûýÉÈÀÁÅÆÇÑÓØÚ€")

_LABELS = {
    "utf-8": "UTF-8",
    "utf-8-sig": "UTF-8",
    "utf-16": "UTF-16",
    "utf-16-le": "UTF-16",
    "utf-16-be": "UTF-16",
    "utf-32": "UTF-32",
    "cp1252": "Windows-1252",
    "cp850": "MS-DOS (code page 850)",
    "mac_roman": "Mac Roman",
}


@dataclass(frozen=True)
class Encoding:
    codec: str
    # The file does not say how it is encoded; this is the reading that fits best.
    guessed: bool = False
    # For the codec: "replace" when a UTF-8 file has a few broken characters.
    errors: str = "strict"

    @property
    def label(self) -> str:
        return _LABELS.get(self.codec, self.codec)


@dataclass(frozen=True)
class CsvFormat:
    encoding: Encoding
    delimiter: str
    # Lines above the header: "sep=;" or the title of a report.
    skip_lines: int = 0


def detect_encoding(path: Path) -> Encoding:
    """Reads the whole file: one umlaut in the last line decides as much as one in the first."""
    with path.open("rb") as fh:
        head = fh.read(4096)
        for bom, codec in _BOMS:
            if head.startswith(bom):
                return Encoding(codec)
        # UTF-16 without a mark: every other byte of western text is zero.
        half = max(len(head) // 2, 1)
        if head[1::2].count(0) > 0.4 * half:
            return Encoding("utf-16-le", guessed=True)
        if head[0::2].count(0) > 0.4 * half:
            return Encoding("utf-16-be", guessed=True)

        fh.seek(0)
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while chunk := fh.read(_CHUNK_BYTES):
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
            return Encoding("utf-8")
        except UnicodeDecodeError:
            pass

        fh.seek(0)
        broken = letters = 0
        high_bytes: Counter[int] = Counter()
        lenient = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := fh.read(_CHUNK_BYTES):
            text = lenient.decode(chunk)
            bad = text.count("\ufffd")
            broken += bad
            letters += len(text) - len(text.encode("ascii", "ignore")) - bad
            high_bytes.update(chunk.translate(None, bytes(range(128))))
    # Two or more bytes that form a UTF-8 character by accident are rare: a file with many
    # of them and a few bad bytes is UTF-8 that was damaged, not a Windows file.
    if letters > 10 * broken:
        return Encoding("utf-8", guessed=True, errors="replace")

    def western_letters(codec: str) -> int:
        return sum(
            count
            for byte, count in high_bytes.items()
            if bytes([byte]).decode(codec, "replace") in _WESTERN_LETTERS
        )

    # Bytes the code page leaves undefined become a replacement character, not a failure.
    return Encoding(max(_SINGLE_BYTE, key=western_letters), guessed=True, errors="replace")


def detect_csv_format(path: Path) -> CsvFormat:
    encoding = detect_encoding(path)
    with path.open("r", encoding=encoding.codec, errors="replace", newline="") as fh:
        head = fh.read(_HEAD_BYTES)
        if fh.read(1):  # cut in the middle of a line
            head = head[: head.rfind("\n") + 1] or head

    first, _, rest = head.partition("\n")
    declared = first.strip().strip('"').lower()
    if declared.startswith("sep=") and len(declared) <= 5:
        delimiter = first.strip().strip('"')[4:5] or "\t"
        return CsvFormat(encoding, delimiter, 1 + _title_lines(rest, delimiter))
    delimiter = _delimiter(head)
    return CsvFormat(encoding, delimiter, _title_lines(head, delimiter))


def _rows(text: str, delimiter: str) -> list[tuple[int, list[str]]]:
    """The first rows, each with the number of lines read before it."""
    rows: list[tuple[int, list[str]]] = []
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    before = 0
    try:
        for row in reader:
            if row:
                rows.append((before, row))
            before = reader.line_num
            if len(rows) >= _HEAD_ROWS:
                break
    except csv.Error:
        pass  # an unclosed quote: the import names the line
    return rows


def _usual_width(rows: list[tuple[int, list[str]]]) -> int:
    return Counter(len(row) for _, row in rows).most_common(1)[0][0] if rows else 0


def _delimiter(text: str) -> str:
    """The delimiter that cuts the lines into the same number of columns. A decimal comma cuts
    a semicolon file into pieces too, but into fewer or uneven ones."""
    best, best_score = ",", 0.0
    for candidate in DELIMITERS:
        rows = _rows(text, candidate)
        width = _usual_width(rows)
        if width < 2:
            continue
        even = sum(len(row) == width for _, row in rows) / len(rows)
        score = width * (even if even >= 0.8 else even / 4)
        if score > best_score:
            best, best_score = candidate, score
    return best


def _title_lines(text: str, delimiter: str) -> int:
    """How many lines stand above the header. 0 unless the first row clearly is not one."""
    rows = _rows(text, delimiter)
    width = _usual_width(rows)
    if width < 2:
        return 0

    for before, row in rows[:_MAX_TITLE_ROWS]:
        filled = sum(1 for cell in row if cell.strip())
        # A title, a date or an empty line, padded with delimiters or not.
        if filled > 1 and filled > width / 3:
            return before
    return 0


__all__ = [
    "DELIMITERS",
    "CsvFormat",
    "Encoding",
    "detect_csv_format",
    "detect_encoding",
]
