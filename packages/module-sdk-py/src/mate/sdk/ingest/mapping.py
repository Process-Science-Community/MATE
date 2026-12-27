"""Canonical column-role resolution for event-log ingest.

The platform contract is that every imported log exposes the three mandatory
roles - ``case_id`` / ``activity`` / ``timestamp`` - plus optional
``end_timestamp`` / ``resource`` / ``cost`` / ``role`` / ``lifecycle``. Source
files name those columns however they like, so at import we map source columns
onto the canonical roles.

Resolution is **best-effort and never blocks an import**. For each role we look at

1. an explicit user override (the import wizard, the log's settings → "Column roles"),
2. an *exact* header match (case- and punctuation-insensitive) against the
   role name or one of its known aliases,
3. *words* in the header that point to the role, in English or German,
4. the *data* in a sample. It settles what a header leaves open: an ``ID`` that is
   different in every row is not the case, a date that never changes within a case is
   not when its steps happened.

Anything resolved by (3) or (4) alone - or a required role that stays unresolved -
marks the result ``needs_review`` so the UI can prompt the user to confirm the
mapping. This is the source of truth shared by every parser and the re-map flow.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

REQUIRED_ROLES: tuple[str, ...] = ("case_id", "activity", "timestamp")
OPTIONAL_ROLES: tuple[str, ...] = ("end_timestamp", "resource", "cost", "role", "lifecycle")
ALL_ROLES: tuple[str, ...] = REQUIRED_ROLES + OPTIONAL_ROLES

# Header aliases per role, best first. The XES standard keys (`concept:name`,
# `time:timestamp`, …) normalise into these too, so a non-standard XES log that
# slips past the parser's standard-key map is still recoverable here.
ROLE_ALIASES: dict[str, list[str]] = {
    "case_id": [
        "case_id", "case", "case concept name", "trace_id", "trace", "case number", "case key",
        "process instance id", "fall", "fall id", "fallnummer", "fall nr", "id",
    ],
    "activity": [
        "activity", "activity name", "concept name", "aktivität", "prozessschritt",
        "arbeitsschritt", "tätigkeit", "task", "event", "action", "operation", "step", "schritt",
        "ereignis",
    ],
    "timestamp": [
        "timestamp", "time timestamp", "event time", "event timestamp", "zeitstempel",
        "zeitpunkt", "time", "datetime", "date", "start_timestamp", "start", "start time", "datum",
    ],
    "end_timestamp": [
        "end_timestamp", "complete_timestamp", "time complete", "completion", "end", "end time",
        "finish", "complete", "ende", "endzeit",
    ],
    "resource": [
        "resource", "org resource", "user", "agent", "performer", "employee", "worker",
        "username", "bearbeiter", "sachbearbeiter", "mitarbeiter", "benutzer", "benutzername",
        "ressource",
    ],
    "cost": ["cost", "cost total", "amount", "price", "value", "total", "kosten", "betrag"],
    "role": ["role", "org role", "group", "position", "department", "rolle", "abteilung"],
    "lifecycle": ["lifecycle", "lifecycle transition", "transition", "event type", "status"],
}  # fmt: skip

# Aliases that name other things just as often. They lose to a better header or to the data.
_WEAK_ALIASES: dict[str, frozenset[str]] = {
    "case_id": frozenset({"id"}),
    "activity": frozenset({"task", "event", "action", "operation", "step", "schritt", "ereignis"}),
    "timestamp": frozenset({"time", "date", "start", "starttime", "datum"}),
    "cost": frozenset({"value", "total"}),
    "role": frozenset({"group", "position"}),
    "lifecycle": frozenset({"eventtype", "status"}),
}

# Words in a header and what they say about a role. A word of five letters or more also
# counts inside a longer one: German writes "Rechnungsnummer" and "Buchungsdatum".
_WORDS: dict[str, dict[float, str]] = {
    "case_id": {
        3: "ebeln vbeln belnr aufnr",
        2: "case fall vorgang ticket incident order auftrag bestell beleg rechnung invoice"
        " antrag claim request issue instance shipment lieferung application process"
        " reklamation schaden project projekt purchase patient",
        1.9: "id nr no number nummer num key ref reference referenz kennung",
        -4: "row line pos posnr item zeile position history change aenderung sys event log"
        " user customer kunde kunden employee mitarbeiter personal vendor lieferant material"
        " company client mandant task step activity transaction transaktion amount type date"
        " datum time zeit batch parent",
    },
    "activity": {
        4: "activity aktivitaet task taetigkeit schritt step arbeitsgang",
        3: "stage status state event ereignis action aktion vorgang operation phase to"
        " new neuer neu milestone meilenstein",
        2: "transaktion transaction process prozess",
        1: "text name description beschreibung bezeichnung value wert",
        -3: "id nr no number nummer key by von user benutzer bearbeiter mitarbeiter date"
        " datum time zeit am from old alt alter previous ernam usnam comment kommentar"
        " customer kunde vendor lieferant company summary titel title code",
    },
    "timestamp": {
        5: "timestamp zeitstempel zeitpunkt",
        3: "completed finished erledigt fertig end ende finish abgeschlossen changed modified"
        " updated geaendert executed performed cpudt aedat udate",
        3.2: "start started begin beginn gestartet von ab",
        2.5: "date datum time zeit uhrzeit datetime am on at budat erdat",
        1: "created erstellt angelegt opened logged erfasst",
        -5: "due faellig deadline planned geplant plan soll target ziel expected erwartet"
        " birth geburt valid gueltig delivery liefertermin zone",
    },
    "end_timestamp": {
        4: "end ende finish finished completed complete completion fertig abgeschlossen bis",
        -5: "due faellig deadline planned geplant soll target expected erwartet valid gueltig",
    },
    "resource": {
        3: "user username benutzer bearbeiter mitarbeiter resource ressource assigned assignee"
        " author owner agent employee clerk worker performer ernam usnam person zustaendig"
        " verantwortlich",
        2: "by von",
        -4: "id date datum time zeit am on at count anzahl",
    },
    "cost": {
        3: "cost costs kosten betrag amount preis price wrbtr netwr dmbtr summe",
        -4: "center centre kostenstelle stelle id currency waehrung type date datum",
    },
    "role": {3: "role rolle department abteilung"},
    "lifecycle": {3: "lifecycle"},
}  # fmt: skip

# What a data check can say against a column, whatever its header.
_IMPOSSIBLE = -100.0
# Enough rows to judge a column by, and few enough to do it for every column.
_SAMPLE_ROWS = 1000

Quality = Literal["user", "exact", "fuzzy", "fallback"]

_NORMALISE_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_UMLAUTS = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"}
)


def _ascii(value: str) -> str:
    text = unicodedata.normalize("NFC", str(value)).translate(_UMLAUTS)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def normalise_ident(value: str) -> str:
    """Lowercase + strip non-alphanumerics so 'Case ID', 'case-id',
    'Case:Concept:Name', 'caseConceptName' all collapse to a comparable form.
    Umlauts are spelled out: 'Tätigkeit' and 'Taetigkeit' are the same."""
    return _NORMALISE_RE.sub("", _ascii(value).lower())


def _words(header: str) -> list[str]:
    spaced = _CAMEL_RE.sub(" ", _ascii(header))
    return [w for w in _NORMALISE_RE.split(spaced.lower()) if w]


@dataclass
class RoleResolution:
    """The outcome of resolving source columns onto canonical roles."""

    roles: dict[str, str] = field(default_factory=dict)  # role -> source column name
    quality: dict[str, Quality] = field(default_factory=dict)  # role -> how it matched

    @property
    def unresolved_required(self) -> list[str]:
        return [r for r in REQUIRED_ROLES if r not in self.roles]

    @property
    def needs_review(self) -> bool:
        """True when a human should confirm the mapping: any required role was
        guessed (fuzzy/fallback) or could not be resolved at all."""
        if self.unresolved_required:
            return True
        return any(self.quality.get(r) in ("fuzzy", "fallback") for r in REQUIRED_ROLES)

    def as_dict(self) -> dict[str, Any]:
        return {"roles": dict(self.roles), "quality": dict(self.quality)}


def resolve_roles(
    columns: list[str],
    *,
    sample: Any | None = None,
    overrides: dict[str, str] | None = None,
) -> RoleResolution:
    """Resolve canonical roles from a list of source column names.

    ``sample`` is an optional pandas DataFrame with the data to check the headers against;
    its first rows are used. ``overrides`` maps role → source column and wins outright (the
    user picked it); an empty string leaves an optional role empty. A source column is
    claimed by at most one role.
    """
    res = RoleResolution()
    claimed: set[str] = set()
    overrides = overrides or {}

    def claim(role: str, col: str, quality: Quality) -> None:
        res.roles[role] = col
        res.quality[role] = quality
        claimed.add(col)

    for role in ALL_ROLES:
        col = overrides.get(role)
        if col and col in columns and col not in claimed:
            claim(role, col, "user")

    data = _Data(sample) if sample is not None else None
    # A column that carries another role's unmistakable name is not up for guessing.
    reserved = {role: {c for c in columns if _exact(role, c) == "strong"} for role in ALL_ROLES}

    # Required roles first: a log needs a timestamp more than an end timestamp.
    for role in ALL_ROLES:
        if role in res.roles or (role in OPTIONAL_ROLES and overrides.get(role) == ""):
            continue
        taken = claimed | {c for other in ALL_ROLES if other != role for c in reserved[other]}
        choice = _best(role, [c for c in columns if c not in taken], data, res.roles)
        if choice is None and role == "timestamp":
            # The only time in the log is when a step ended. Then that is when it happened.
            ends = [c for c in columns if c in reserved["end_timestamp"] and c not in claimed]
            choice = _best(role, ends, data, res.roles)
        if choice is not None:
            claim(role, *choice)

    return res


def _exact(role: str, column: str) -> Literal["strong", "weak"] | None:
    norm = normalise_ident(column)
    if norm not in (normalise_ident(a) for a in (role, *ROLE_ALIASES[role])):
        return None
    return "weak" if norm in _WEAK_ALIASES.get(role, frozenset()) else "strong"


def _best(
    role: str, columns: list[str], data: _Data | None, found: dict[str, str]
) -> tuple[str, Quality] | None:
    """The best column for ``role`` and how sure that is, or None if none will do."""
    aliases = [normalise_ident(a) for a in (role, *ROLE_ALIASES[role])]
    best: tuple[float, str, Quality] | None = None
    for col in columns:
        match = _exact(role, col)
        if match is not None:
            # Alias order is priority order (the role's own name first): a log with both
            # `activity` (XES concept:name) and a domain `Action` column must map `activity`,
            # whatever the column order.
            name = (20.0 if match == "strong" else 5.0) - aliases.index(normalise_ident(col)) / 100
        else:
            name = _word_score(role, col)
        fit = data.fit(role, col, found) if data is not None else 0.0
        if match is None and name <= 0:
            # The header says nothing or something else. Only the data can make the case.
            if role not in REQUIRED_ROLES or data is None or fit < 1:
                continue
            quality: Quality = "fallback"
            score = (fit + name) / 100
        else:
            quality = "exact" if match == "strong" or (match and fit >= 0) else "fuzzy"
            score = name + fit
            if score <= 0 and match != "strong":
                continue
        if match != "strong" and fit <= _IMPOSSIBLE:
            continue
        if best is None or score > best[0]:
            best = (score, col, quality)
    return None if best is None else (best[1], best[2])


def _word_score(role: str, column: str) -> float:
    words = _words(column)
    score = 0.0
    for weight, vocabulary in _WORDS[role].items():
        listed = vocabulary.split()
        if any(w in listed or any(len(v) >= 5 and v in w for v in listed) for w in words) or (
            # Compounds with a short tail: "Belegnr", "Vorgangsid".
            weight > 0
            and role == "case_id"
            and any(len(w) > 5 and w.endswith(("nr", "id")) for w in words)
            and "nr" in listed
        ):
            score += weight
    if role == "activity" and "assigned" in words:
        score -= 3  # "Assigned To" is a person, "To" alone a new state
    return score


class _Data:
    """What the values of a column say for or against a role."""

    def __init__(self, sample: Any) -> None:
        self.frame = sample.head(_SAMPLE_ROWS)
        self.columns = set(self.frame.columns)
        self.unique = self.frame.columns.is_unique
        self._dates: dict[str, Any] = {}

    def fit(self, role: str, column: str, found: dict[str, str]) -> float:
        """Positive: looks like it. Negative: does not. ``_IMPOSSIBLE``: cannot be."""
        if not self.unique or column not in self.columns:
            return 0.0
        values = self._present(column)
        if values.empty:
            return -4.0 if role in REQUIRED_ROLES else _IMPOSSIBLE
        check: Callable[[str, Any, str | None], float] = getattr(self, f"_{role}", self._any)
        return check(column, values, found.get("case_id"))

    def _present(self, column: str) -> Any:
        values = self.frame[column].dropna()
        return values[values.astype("str").str.strip() != ""]

    def _any(self, column: str, values: Any, case: str | None) -> float:
        return 0.0

    def _share_numeric(self, values: Any) -> float:
        from mate.sdk.ingest.parquet_coerce import to_number_robust

        return float(to_number_robust(values.head(100)).notna().mean())

    def dates(self, column: str) -> Any | None:
        """The column as timestamps, or None if it does not hold dates."""
        if column not in self._dates:
            from mate.sdk.ingest.parquet_coerce import to_datetime_robust

            values = self._present(column)
            parsed = None
            # A look at a few first: most columns of a wide table are not dates.
            if to_datetime_robust(values.head(20), utc=True).notna().mean() >= 0.7:
                parsed = to_datetime_robust(values, utc=True)
                if parsed.notna().mean() < 0.7:
                    parsed = None
            self._dates[column] = parsed
        return self._dates[column]

    def _changes_within_case(self, column: str, case: str | None) -> bool | None:
        """False if every case has a single value: an attribute of the case, not of a step."""
        if case is None or case not in self.columns or case == column:
            return None
        frame = self.frame[[case, column]].astype("str")
        per_case = frame.groupby(case)[column].agg(["size", "nunique"])
        repeated = per_case[per_case["size"] > 1]
        if len(repeated) < 2:
            return None
        return bool((repeated["nunique"] > 1).mean() > 0.1)

    def _case_id(self, column: str, values: Any, case: str | None) -> float:
        distinct = int(values.nunique())
        if self.dates(column) is not None and self._share_numeric(values) < 1:
            return -5.0
        if distinct <= 1:
            return -4.0 if len(values) > 5 else 0.0
        if distinct == len(values):
            # Every row its own case. In a very short file that can still be so.
            return -4.0 if len(values) >= 20 else -1.0
        return 1.0 if distinct < 0.9 * len(values) else 0.0

    def _activity(self, column: str, values: Any, case: str | None) -> float:
        distinct = int(values.nunique())
        if self.dates(column) is not None:
            return _IMPOSSIBLE
        if distinct <= 1:
            return -4.0 if len(values) > 5 else 0.0
        if distinct == len(values) and len(values) >= 20:
            return -4.0
        score = 1.0 if self._share_numeric(values) < 0.5 else -2.0
        if distinct <= max(5, 0.3 * len(values)):
            score += 1
        changes = self._changes_within_case(column, case)
        if changes is not None:
            score += 1 if changes else -4
        return score

    def _timestamp(self, column: str, values: Any, case: str | None) -> float:
        dates = self.dates(column)
        if dates is None:
            return _IMPOSSIBLE
        score = 1.0
        if bool((dates.dropna() != dates.dropna().dt.normalize()).any()):
            score += 0.5  # with a time of day
        changes = self._changes_within_case(column, case)
        if changes is not None:
            score += 1 if changes else -3
        return score

    def _end_timestamp(self, column: str, values: Any, case: str | None) -> float:
        return _IMPOSSIBLE if self.dates(column) is None else 1.0

    def _resource(self, column: str, values: Any, case: str | None) -> float:
        return _IMPOSSIBLE if self.dates(column) is not None else 0.0

    def _cost(self, column: str, values: Any, case: str | None) -> float:
        return 0.0 if self._share_numeric(values) >= 0.7 else _IMPOSSIBLE

    def _role(self, column: str, values: Any, case: str | None) -> float:
        return _IMPOSSIBLE if self._share_numeric(values) > 0.5 else 0.0


def dedupe_case_insensitive_columns(columns: list[str]) -> dict[str, str]:
    """Map columns onto names that are unique *case-insensitively*.

    The events dataset is always queried through DuckDB, whose column
    identifiers are case-insensitive: a frame carrying two columns that differ
    only in case (e.g. a domain ``Activity`` attribute alongside the canonical
    ``activity`` role) collapses on read - DuckDB silently renames the second to
    ``activity_1`` - so modules reading ``activity`` get the wrong column or
    none at all. We therefore guarantee at write time that no two stored columns
    collide.

    Canonical roles win their exact slot; any other column that case-collides is
    moved aside to ``<name>__src`` (``__src2`` … on further collisions). Returns
    an ``old -> new`` rename map (identity for untouched columns).
    """
    taken: dict[str, str] = {}  # lower-cased name -> the column that owns it
    rename: dict[str, str] = {}
    # Reserved canonical roles claim their slot first, so a stray case-variant
    # of a role never displaces the normalised column the platform relies on.
    for col in columns:
        if col in ALL_ROLES and col.lower() not in taken:
            taken[col.lower()] = col
            rename[col] = col
    for col in columns:
        if col in rename:
            continue
        low = col.lower()
        if low not in taken:
            taken[low] = col
            rename[col] = col
            continue
        candidate = f"{col}__src"
        n = 2
        while candidate.lower() in taken:
            candidate = f"{col}__src{n}"
            n += 1
        taken[candidate.lower()] = candidate
        rename[col] = candidate
    return rename


def apply_roles(df: Any, resolution: RoleResolution) -> Any:
    """Rename a DataFrame's source columns onto their canonical role names.

    Collision-safe: if a *non-chosen* column already carries a canonical name
    (e.g. a stray ``activity`` column while the user mapped activity onto
    ``Activity``), it is moved aside to ``<name>__src`` so the chosen source
    wins the canonical slot. Returns the same frame for chaining.
    """
    targets = {role: src for role, src in resolution.roles.items()}
    chosen = set(targets.values())
    # Displace any column that occupies a target canonical name but isn't the
    # column we picked for that role.
    displace: dict[str, str] = {}
    for role in targets:
        if role in df.columns and df.columns.tolist().count(role) and role not in chosen:
            displace[role] = f"{role}__src"
    if displace:
        df = df.rename(columns=displace)
    rename = {src: role for role, src in targets.items() if src != role}
    if rename:
        df = df.rename(columns=rename)
    return df
