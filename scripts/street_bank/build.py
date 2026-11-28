"""Build `src/svitlo/geo/street_bank.json`: Kyiv street label → bank of the Dnipro.

    uv run python scripts/street_bank/build.py [--refresh]

The labels are the DTEK and YASNO street lists in `inputs/`. Each one is matched by
name, never by house number, against two official sources:

1. KMDA «Адресний реєстр» `register.csv` (data.kyivcity.gov.ua, Open Data Licence),
   downloaded once into the gitignored `.cache/`; `--refresh` downloads it again.
2. The 2021 street registry `inputs/reestr_streets_kyiv_2021.xlsx` (data.gov.ua, CC BY),
   which also lists former names.

Cascade: exact typed → exact any type → former name → subset (weak) → fuzzy ≥ 0.90
(weak). The label's own district/neighbourhood hints win. A bank is set only when every
candidate district lies on one bank, and `overrides.json` has the last word. Labels the
bot has to ask about go to `review_queue.tsv` for the maintainer.
"""

import argparse
import csv
import hashlib
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import StrEnum
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import httpx

from svitlo.geo.bank import BankStatus
from svitlo.geo.normalize import (
    DISTRICTS,
    HintKind,
    LabelKey,
    ParsedLabel,
    canon_district,
    canon_type,
    clean,
    parse_label,
    tokens,
)
from svitlo.sources.http import USER_AGENT

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
INPUTS = HERE / "inputs"
CACHE = HERE / ".cache"
DTEK_LABELS = INPUTS / "dtek_streets.json"
YASNO_LABELS = INPUTS / "yasno_streets.json"
REGISTRY_2021 = INPUTS / "reestr_streets_kyiv_2021.xlsx"
OVERRIDES = HERE / "overrides.json"
REVIEW_QUEUE = HERE / "review_queue.tsv"
OUTPUT = ROOT / "src" / "svitlo" / "geo" / "street_bank.json"

CKAN_PACKAGE_URL = (
    "https://data.kyivcity.gov.ua/api/3/action/package_show?id=adresnyi-reiestr-aparat"
)
REGISTER_DATASET_URL = "https://data.kyivcity.gov.ua/dataset/adresnyi-reiestr-aparat"
REGISTER_RESOURCE = "register.csv"
REGISTER_COLUMNS = ("addressThoroughfareType", "addressThoroughfare", "district")
REGISTRY_2021_URL = "https://data.gov.ua/dataset/b83d5f69-4302-4c47-9ff7-e9cbac405db4"
REGISTRY_2021_DATE = "2021-09-30"
# 2021 registry layout: data from row 4; C name, D type, E district(s), K former names,
# L former type.
REGISTRY_FIRST_ROW = 4
COL_NAME, COL_TYPE, COL_DISTRICTS, COL_FORMER_NAMES, COL_FORMER_TYPE = 2, 3, 4, 10, 11
ATTRIBUTION = (
    "Адресний реєстр м. Києва: КМДА / Департамент містобудування та архітектури, "
    "data.kyivcity.gov.ua, Open Data Licence. "
    "Реєстр вулиць м. Києва (2021): Департамент містобудування та архітектури м. Києва, "
    "data.gov.ua, CC BY."
)

LEFT_BANK_DISTRICTS = frozenset({"Дарницький", "Деснянський", "Дніпровський"})
FUZZY_CUTOFF = 0.9
COVERAGE_TARGET = 0.85
DOWNLOAD_TIMEOUT_S = 120.0
CONFIDENT = (BankStatus.AUTO, BankStatus.HINT, BankStatus.OVERRIDE)
NEEDS_REVIEW = (
    BankStatus.REVIEW,
    BankStatus.AMBIGUOUS,
    BankStatus.UNMATCHED,
    BankStatus.OUTSIDE,
)
REVIEW_COLUMNS = (
    "label",
    "status",
    "bank",
    "level",
    "candidate_districts",
    "sources",
    "matched",
    "hints",
    "name_conflict",
    "suggested_bank",
    "lists",
    "note",
)
_ETAG_MD5_RE = re.compile(r'^(?:W/)?"?([0-9a-fA-F]{32})(?=[":]|$)')
_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SHEET_RE = re.compile(r"xl/worksheets/sheet(\d+)\.xml")
_FORMER_SPLIT_RE = re.compile(r";| та ")
_PARENS_RE = re.compile(r"\(.*?\)")


class BuildError(Exception):
    """A source could not be fetched or does not look like what the build expects."""


class Level(StrEnum):
    EXACT = "exact"
    EXACT_OTHER_TYPE = "exact_othertype"
    FORMER = "former"
    FORMER_OTHER_TYPE = "former_othertype"
    SUBSET = "subset"
    FUZZY = "fuzzy"
    NONE = "none"
    EMPTY = "empty"


STRONG_LEVELS = (Level.EXACT, Level.FORMER)


def bank_of(district: str) -> str:
    return "L" if district in LEFT_BANK_DISTRICTS else "R"


# ---------------------------------------------------------------- sources


@dataclass(frozen=True, slots=True)
class Match:
    level: Level
    districts: dict[str, frozenset[str]]  # candidate district → source tags ("reg", "x21")
    names: tuple[str, ...]  # matched source names, for the review queue


class Index:
    """Source street names by matching key, current and former, with their districts."""

    def __init__(self) -> None:
        self.current: defaultdict[LabelKey, defaultdict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        self.former: defaultdict[LabelKey, defaultdict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        self.names: defaultdict[LabelKey, set[str]] = defaultdict(set)

    def add(
        self,
        street_type: str | None,
        name: str,
        districts: Iterable[str | None],
        source: str,
        *,
        former: bool = False,
    ) -> None:
        key = (street_type, tokens(name))
        known = [d for d in districts if d]
        if not key[1] or not known:
            return
        table = self.former if former else self.current
        for district in known:
            table[key][district].add(source)
        self.names[key].add(f"{street_type or ''} {clean(name)}".strip())

    def found(
        self,
        level: Level,
        table: Mapping[LabelKey, Mapping[str, set[str]]],
        keys: Iterable[LabelKey],
    ) -> Match:
        districts: defaultdict[str, set[str]] = defaultdict(set)
        names: set[str] = set()
        for key in keys:
            for district, sources in table[key].items():
                districts[district] |= sources
            names |= self.names[key]
        return Match(level, {d: frozenset(s) for d, s in districts.items()}, tuple(sorted(names)))


def _cell_value(value: str | None) -> str | None:
    """A source cell, with '' and the register's 'null' as None."""
    value = (value or "").strip()
    return None if value in ("", "null") else value


def source_type(value: str | None) -> str | None:
    """Canonical street type of a source cell; unknown types are kept as written."""
    value = _cell_value(value)
    if value is None:
        return None
    return canon_type(value) or clean(value).lower()


def _districts(cell: str) -> list[str | None]:
    return [canon_district(part) for part in cell.split(",")]


def load_register(index: Index, path: Path) -> int:
    """Add the KMDA register's streets; returns the number of rows read."""
    rows = 0
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(REGISTER_COLUMNS) - set(reader.fieldnames or ())
        if missing:
            raise BuildError(f"{path}: no columns {sorted(missing)}; not the KMDA register?")
        for row in reader:
            rows += 1
            name, district = _cell_value(row["addressThoroughfare"]), _cell_value(row["district"])
            if name and district:
                street_type = source_type(row["addressThoroughfareType"])
                index.add(street_type, name, _districts(district), "reg")
    return rows


def _column(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref)
    if letters is None:
        raise BuildError(f"bad cell reference {ref!r}")
    number = 0
    for ch in letters.group(0):
        number = number * 26 + ord(ch) - ord("A") + 1
    return number - 1


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_XLSX_NS}t"))
    value = cell.find(f"{_XLSX_NS}v")
    if value is None or value.text is None:
        return ""
    return shared[int(value.text)] if kind == "s" else value.text


def read_xlsx_rows(path: Path) -> list[tuple[int, list[str]]]:
    """(row number, cell texts) for the first worksheet of an .xlsx file, stdlib only."""
    with zipfile.ZipFile(path) as book:
        names = book.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            table = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
            shared = [
                "".join(t.text or "" for t in item.iter(f"{_XLSX_NS}t"))
                for item in table.findall(f"{_XLSX_NS}si")
            ]
        sheets = sorted((int(m.group(1)), n) for n in names if (m := _SHEET_RE.fullmatch(n)))
        if not sheets:
            raise BuildError(f"{path}: no worksheet")
        sheet = ElementTree.fromstring(book.read(sheets[0][1]))
    rows: list[tuple[int, list[str]]] = []
    number = 0
    for row in sheet.iter(f"{_XLSX_NS}row"):
        number = int(row.get("r") or number + 1)
        cells: dict[int, str] = {}
        for cell in row.findall(f"{_XLSX_NS}c"):
            ref = cell.get("r")
            cells[_column(ref) if ref else max(cells, default=-1) + 1] = _cell_text(cell, shared)
        if cells:
            rows.append((number, [cells.get(i, "") for i in range(max(cells) + 1)]))
    return rows


def _col(cells: list[str], col: int) -> str:
    return cells[col].strip() if col < len(cells) else ""


def load_registry_2021(index: Index, path: Path) -> int:
    """Add the 2021 registry's streets and former names; returns the rows with a name."""
    rows = 0
    for number, cells in read_xlsx_rows(path):
        name = _col(cells, COL_NAME)
        if number < REGISTRY_FIRST_ROW or not name:
            continue
        rows += 1
        districts = _districts(_col(cells, COL_DISTRICTS))
        street_type = source_type(_col(cells, COL_TYPE))
        index.add(street_type, name, districts, "x21")
        former_names = _col(cells, COL_FORMER_NAMES)
        if former_names:
            former_type = source_type(_col(cells, COL_FORMER_TYPE)) or street_type
            for old in _FORMER_SPLIT_RE.split(_PARENS_RE.sub("", former_names)):
                if old.strip():
                    index.add(former_type, old, districts, "x21", former=True)
    return rows


@dataclass(frozen=True, slots=True)
class BuiltIndex:
    index: Index
    register_rows: int
    registry_rows: int


def build_index(register: Path, registry_2021: Path) -> BuiltIndex:
    index = Index()
    register_rows = load_register(index, register)
    registry_rows = load_registry_2021(index, registry_2021)
    return BuiltIndex(index, register_rows, registry_rows)


# ---------------------------------------------------------------- matching


def _digits(words: frozenset[str]) -> frozenset[str]:
    return frozenset(w for w in words if any(c.isdigit() for c in w))


def _same_type(street_type: str | None, key_type: str | None) -> bool:
    """Types are compatible unless both are known and differ."""
    return not (street_type and key_type and key_type != street_type)


def _subset_keys(index: Index, street_type: str | None, words: frozenset[str]) -> list[LabelKey]:
    """Source names that add one or two words to the label ('Булаховського' ⊂ 'Академіка
    Булаховського'). One-letter label words must be initials of the added words."""
    initials = {w for w in words if len(w) == 1}
    core = words - initials
    if not core or max(map(len, core)) < 4:
        return []
    keys = []
    for key in index.current:
        key_type, key_words = key
        if not _same_type(street_type, key_type) or not core < key_words:
            continue
        extra = key_words - core
        if len(extra) > 2 or _digits(extra):
            continue
        if all(any(e.startswith(i) for e in extra) for i in initials):
            keys.append(key)
    return keys


def _fuzzy_keys(index: Index, street_type: str | None, words: frozenset[str]) -> list[LabelKey]:
    """The most similar source names (ratio ≥ 0.90) with a compatible type, same numbers."""
    label = " ".join(sorted(words))
    digits = _digits(words)
    best, keys = 0.0, []
    for key in index.current:
        key_type, key_words = key
        if not _same_type(street_type, key_type) or _digits(key_words) != digits:
            continue
        matcher = SequenceMatcher(None, label, " ".join(sorted(key_words)))
        if matcher.real_quick_ratio() < FUZZY_CUTOFF or matcher.quick_ratio() < FUZZY_CUTOFF:
            continue
        ratio = matcher.ratio()
        if ratio < FUZZY_CUTOFF:
            continue
        if ratio > best + 1e-9:
            best, keys = ratio, [key]
        elif abs(ratio - best) < 1e-9:
            keys.append(key)
    return keys


def match(index: Index, street_type: str | None, name: str) -> Match:
    """Candidate districts of a label's street, by the first cascade level that matches."""
    words = tokens(name)
    if not words:
        return Match(Level.EMPTY, {}, ())
    if street_type and (street_type, words) in index.current:
        return index.found(Level.EXACT, index.current, [(street_type, words)])
    keys = [k for k in index.current if k[1] == words]
    if keys:
        level = Level.EXACT_OTHER_TYPE if street_type else Level.EXACT
        return index.found(level, index.current, keys)
    if street_type and (street_type, words) in index.former:
        return index.found(Level.FORMER, index.former, [(street_type, words)])
    keys = [k for k in index.former if k[1] == words]
    if keys:
        return index.found(Level.FORMER_OTHER_TYPE, index.former, keys)
    keys = _subset_keys(index, street_type, words)
    if keys:
        return index.found(Level.SUBSET, index.current, keys)
    keys = _fuzzy_keys(index, street_type, words)
    if keys:
        return index.found(Level.FUZZY, index.current, keys)
    return Match(Level.NONE, {}, ())


@dataclass(slots=True)
class Decision:
    label: str  # clean label: the key in street_bank.json
    parsed: ParsedLabel
    match: Match
    status: BankStatus = BankStatus.UNMATCHED
    bank: str | None = None  # "L"/"R"; for review/outside only a suggestion
    districts: list[str] = field(default_factory=list)  # what the bank rests on
    hint_districts: list[str] = field(default_factory=list)
    name_conflict: bool = False  # the hinted bank has no namesake in the sources
    suggested_bank: str | None = None  # from hinted namesakes; review queue only
    note: str = ""


def _hint_bank(kind: HintKind, value: str) -> str:
    return value if kind is HintKind.BANK else bank_of(value)


def decide(label: str, index: Index) -> Decision:
    """Bank of one label: outside-Kyiv hints, then location hints, then the name match."""
    parsed = parse_label(label)
    found = match(index, parsed.type, parsed.name)
    decision = Decision(clean(label), parsed, found)
    candidates = sorted(found.districts)
    name_banks = {bank_of(d) for d in candidates}
    outside = [h for h in parsed.hints if h.kind is HintKind.OUTSIDE and h.value]
    located = [
        (h.kind, h.value)
        for h in parsed.hints
        if h.value and h.kind in (HintKind.DISTRICT, HintKind.NEIGHBOURHOOD, HintKind.BANK)
    ]
    if outside:
        decision.status, decision.bank = BankStatus.OUTSIDE, outside[0].value
    elif located:
        hint_districts = sorted({value for kind, value in located if kind is not HintKind.BANK})
        hint_banks = {_hint_bank(kind, value) for kind, value in located}
        if len(hint_banks) == 1:
            bank = hint_banks.pop()
            decision.status, decision.bank = BankStatus.HINT, bank
            decision.hint_districts = hint_districts
            decision.districts = hint_districts or [d for d in candidates if bank_of(d) == bank]
            decision.name_conflict = bool(name_banks) and bank not in name_banks
        else:
            decision.status, decision.districts = BankStatus.AMBIGUOUS, hint_districts
    elif found.level in (Level.NONE, Level.EMPTY):
        decision.status = BankStatus.UNMATCHED
    elif len(name_banks) == 1:
        strong = found.level in STRONG_LEVELS
        decision.status = BankStatus.AUTO if strong else BankStatus.REVIEW
        decision.bank, decision.districts = name_banks.pop(), candidates
    else:
        decision.status, decision.districts = BankStatus.AMBIGUOUS, candidates
    return decision


def sibling_pass(decisions: Iterable[Decision]) -> None:
    """Suggest a bank for an unhinted ambiguous label from its hinted namesakes.

    The districts its hinted siblings claim are dropped from its candidates. This is
    only a suggestion for the review queue: YASNO house lists refuted it for «вул. Миру».
    """
    groups: defaultdict[LabelKey, list[Decision]] = defaultdict(list)
    for decision in decisions:
        groups[decision.parsed.key].append(decision)
    for group in groups.values():
        claimed = {district for d in group for district in d.hint_districts}
        if not claimed:
            continue
        for d in group:
            if d.status is BankStatus.AMBIGUOUS and not d.parsed.hints:
                banks = {bank_of(x) for x in set(d.match.districts) - claimed}
                if len(banks) == 1:
                    d.suggested_bank = banks.pop()


@dataclass(frozen=True, slots=True)
class Override:
    bank: str | None  # "L"/"R"; None drops a wrong match so that the bot asks the user
    district: str | None
    note: str


def load_overrides(path: Path) -> dict[str, Override]:
    """`{label: {bank, district, note}}`; the bank and the district must agree."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    overrides = {}
    for label, item in raw.items():
        bank, district = item.get("bank"), item.get("district")
        if bank not in ("L", "R", None):
            raise ValueError(f"override {label!r}: bank must be 'L', 'R' or null, not {bank!r}")
        if district is not None and (
            district not in DISTRICTS or bank is None or bank_of(district) != bank
        ):
            raise ValueError(f"override {label!r}: district {district!r} is not on bank {bank!r}")
        overrides[label] = Override(bank, district, item.get("note", ""))
    return overrides


def decide_all(
    labels: Iterable[str], index: Index, overrides: Mapping[str, Override]
) -> tuple[dict[str, Decision], list[str]]:
    """Decisions keyed by clean label, and the override labels that matched nothing."""
    decisions: dict[str, Decision] = {}
    for label in labels:
        key = clean(label)
        if key not in decisions:
            decisions[key] = decide(key, index)
    sibling_pass(decisions.values())
    unused = []
    for label, override in overrides.items():
        decision = decisions.get(clean(label))
        if decision is None:
            unused.append(label)
            continue
        decision.bank, decision.note = override.bank, override.note
        if override.bank is None:
            decision.status, decision.districts = BankStatus.UNMATCHED, []
        else:
            decision.status = BankStatus.OVERRIDE
            decision.districts = [override.district] if override.district else []
    return decisions, unused


# ---------------------------------------------------------------- output


def entry(decision: Decision) -> dict[str, Any]:
    """The street_bank.json record: bank ("L"/"R"/None), status, districts."""
    return {"b": decision.bank, "s": decision.status.value, "d": list(decision.districts)}


def render_json(meta: Mapping[str, Any], streets: Mapping[str, Mapping[str, Any]]) -> str:
    """`{"meta": …, "streets": …}` with one street per line in sorted order, for small diffs."""
    meta_text = json.dumps(meta, ensure_ascii=False, indent=2).replace("\n", "\n  ")
    lines = [
        f"    {json.dumps(label, ensure_ascii=False)}: "
        f"{json.dumps(streets[label], ensure_ascii=False)}"
        for label in sorted(streets)
    ]
    return '{\n  "meta": ' + meta_text + ',\n  "streets": {\n' + ",\n".join(lines) + "\n  }\n}\n"


def review_rows(
    decisions: Mapping[str, Decision], lists: Mapping[str, set[str]]
) -> list[list[str]]:
    """Labels the bot asks about (and hints that contradict the name), status first."""
    order = {status: i for i, status in enumerate(BankStatus)}
    rows = []
    for label, d in sorted(decisions.items(), key=lambda kv: (order[kv[1].status], kv[0])):
        if d.status not in NEEDS_REVIEW and not (d.status is BankStatus.HINT and d.name_conflict):
            continue
        rows.append(
            [
                label,
                d.status.value,
                d.bank or "",
                d.match.level.value,
                ",".join(sorted(d.match.districts)),
                ",".join(sorted(set().union(*d.match.districts.values()))),
                " | ".join(d.match.names[:6]),
                " | ".join(h.text for h in d.parsed.hints),
                "yes" if d.name_conflict else "",
                d.suggested_bank or "",
                ",".join(sorted(lists.get(label, ()))),
                d.note,
            ]
        )
    return rows


def write_review_queue(path: Path, rows: Iterable[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(REVIEW_COLUMNS)
        writer.writerows(rows)


def status_counts(decisions: Mapping[str, Decision], labels: Iterable[str]) -> dict[str, int]:
    """Statuses of the distinct (clean) labels, in BankStatus order."""
    counts = Counter(decisions[label].status for label in {clean(x) for x in labels})
    return {status.value: counts[status] for status in BankStatus if counts[status]}


def confident_share(counts: Mapping[str, int]) -> float:
    total = sum(counts.values())
    return sum(counts.get(s.value, 0) for s in CONFIDENT) / total if total else 0.0


def print_summary(groups: Mapping[str, Mapping[str, int]]) -> None:
    for name, counts in groups.items():
        total = sum(counts.values())
        if not total:
            continue
        print(f"{name}: {total} labels, auto+hint+override {confident_share(counts):.1%}")
        for status, count in counts.items():
            print(f"  {status:<10} {count:5d} {count / total:6.1%}")


# ---------------------------------------------------------------- inputs


def etag_md5(etag: str | None) -> str | None:
    """The MD5 in an S3-style ETag: '"<md5>"', or '"<md5>:<suffix>"' behind a proxy agent.

    A multipart ETag ('"<hash>-<parts>"') is not the file's MD5 and gives None.
    """
    m = _ETAG_MD5_RE.match(etag or "")
    return m.group(1).lower() if m else None


def file_md5(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()


@dataclass(frozen=True, slots=True)
class RegisterFile:
    path: Path
    url: str
    last_modified: str | None
    md5: str


def resolve_register_url(client: httpx.Client) -> tuple[str, str | None]:
    """URL and last_modified of the `register.csv` resource, from the CKAN package."""
    resp = client.get(CKAN_PACKAGE_URL)
    resp.raise_for_status()
    try:
        package = resp.json()
    except ValueError as exc:
        raise BuildError(f"CKAN answered with a non-JSON body from {resp.url}") from exc
    for resource in package.get("result", {}).get("resources", []):
        if resource.get("name") == REGISTER_RESOURCE:
            return resource["url"], resource.get("last_modified")
    raise BuildError(f"no {REGISTER_RESOURCE!r} resource in {CKAN_PACKAGE_URL}")


def download(client: httpx.Client, url: str, dest: Path) -> tuple[str, str | None]:
    """Stream `url` into `dest`, checking the MD5 against the ETag; returns (md5, etag)."""
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.md5(usedforsecurity=False)
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        etag = resp.headers.get("etag")
        with part.open("wb") as f:
            for chunk in resp.iter_bytes():
                digest.update(chunk)
                f.write(chunk)
    md5 = digest.hexdigest()
    expected = etag_md5(etag)
    if expected is None:
        print(f"warning: ETag {etag!r} has no MD5, download not verified", file=sys.stderr)
    elif expected != md5:
        part.unlink()
        raise BuildError(f"{dest.name}: MD5 {md5} does not match ETag {etag!r}")
    part.replace(dest)
    return md5, etag


def fetch_register(cache: Path = CACHE, *, refresh: bool = False) -> RegisterFile:
    """The cached register.csv, downloaded first if missing, damaged or `refresh` is set."""
    data_path, meta_path = cache / REGISTER_RESOURCE, cache / "register.json"
    if not refresh and data_path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if file_md5(data_path) == meta["md5"]:
            return RegisterFile(data_path, meta["url"], meta["last_modified"], meta["md5"])
        print("cached register.csv does not match its MD5, downloading again", file=sys.stderr)
    cache.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(headers=headers, timeout=DOWNLOAD_TIMEOUT_S, follow_redirects=True) as client:
        url, last_modified = resolve_register_url(client)
        print(f"downloading {url}", file=sys.stderr)
        md5, etag = download(client, url, data_path)
    meta = {"url": url, "last_modified": last_modified, "md5": md5, "etag": etag}
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return RegisterFile(data_path, url, last_modified, md5)


def load_labels(path: Path) -> list[str]:
    """Street labels from a JSON list (DTEK) or `{"streets": {id: label}}` (YASNO)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data["streets"].values()) if isinstance(data, dict) else list(data)


def _repo_path(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def make_meta(
    register: RegisterFile,
    built: BuiltIndex,
    label_files: Mapping[str, tuple[Path, list[str]]],
    counts: Mapping[str, Mapping[str, int]],
) -> dict[str, Any]:
    return {
        "generator": _repo_path(Path(__file__).resolve()),
        "banks": {
            "L": sorted(LEFT_BANK_DISTRICTS),
            "R": sorted(set(DISTRICTS) - LEFT_BANK_DISTRICTS),
        },
        "sources": {
            "register": {
                "title": "Адресний реєстр (register.csv)",
                "publisher": "КМДА / Департамент містобудування та архітектури",
                "license": "Open Data Licence",
                "dataset": REGISTER_DATASET_URL,
                "url": register.url,
                "last_modified": register.last_modified,
                "md5": register.md5,
                "rows": built.register_rows,
            },
            "registry_2021": {
                "title": (
                    "Реєстр вулиць та інших поіменованих елементів міської "
                    "вулично-дорожньої мережі міста Києва (Reestr_streets_Kyiv_2021.xlsx)"
                ),
                "publisher": "Департамент містобудування та архітектури м. Києва",
                "license": "CC BY",
                "dataset": REGISTRY_2021_URL,
                "file": _repo_path(REGISTRY_2021),
                "last_modified": REGISTRY_2021_DATE,
                "md5": file_md5(REGISTRY_2021),
                "rows": built.registry_rows,
            },
            "labels": {
                name: {"file": _repo_path(path), "md5": file_md5(path), "labels": len(set(labels))}
                for name, (path, labels) in label_files.items()
            },
        },
        "counts": counts,
        "attribution": ATTRIBUTION,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build src/svitlo/geo/street_bank.json.")
    parser.add_argument("--refresh", action="store_true", help="download register.csv again")
    args = parser.parse_args(argv)

    try:
        overrides = load_overrides(OVERRIDES)
        register = fetch_register(refresh=args.refresh)
        built = build_index(register.path, REGISTRY_2021)
    except (BuildError, ValueError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    label_files = {"dtek": DTEK_LABELS, "yasno": YASNO_LABELS}
    labels = {name: load_labels(path) for name, path in label_files.items()}
    lists: defaultdict[str, set[str]] = defaultdict(set)
    for name, names in labels.items():
        for label in names:
            lists[clean(label)].add(name)

    decisions, unused = decide_all(lists, built.index, overrides)
    for label in unused:
        print(f"warning: override for a label not in the lists: {label!r}", file=sys.stderr)

    counts = {"all": status_counts(decisions, decisions)}
    counts |= {name: status_counts(decisions, names) for name, names in labels.items()}
    meta = make_meta(
        register,
        built,
        {name: (path, labels[name]) for name, path in label_files.items()},
        counts,
    )
    streets = {label: entry(d) for label, d in decisions.items()}
    OUTPUT.write_text(render_json(meta, streets), encoding="utf-8")
    rows = review_rows(decisions, lists)
    write_review_queue(REVIEW_QUEUE, rows)

    print(f"wrote {_repo_path(OUTPUT)} ({len(streets)} labels)")
    print(f"wrote {_repo_path(REVIEW_QUEUE)} ({len(rows)} labels to review)")
    print_summary(counts)
    if confident_share(counts["dtek"]) < COVERAGE_TARGET:
        print(f"warning: DTEK coverage is below {COVERAGE_TARGET:.0%}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
