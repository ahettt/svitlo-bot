"""The street-bank build's matcher on tiny synthetic register/2021 inputs (no network)."""

import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from xml.sax.saxutils import escape

import pytest

BUILD_PY = Path(__file__).resolve().parents[2] / "scripts" / "street_bank" / "build.py"


def _load_build() -> ModuleType:
    spec = importlib.util.spec_from_file_location("street_bank_build", BUILD_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


build = _load_build()

REGISTER_HEADER = (
    "uid,district,addressThoroughfareType,addressThoroughfare,addressLocatorDesignator"
)
REGISTER_ROWS = [
    "1,Дніпровський,вулиця,Олени Пчілки,1",
    "2,Дніпровський,вулиця,Спортивна,2",
    "3,Печерський,площа,Спортивна,1",
    "4,Деснянський,вулиця,Лесі Українки,3",
    "5,Подільський,вулиця,Лесі Українки,5",
    '6,"Шевченківський, Святошинський, Солом\'янський",проспект,Берестейський,10',
    "7,Дарницький,вулиця,Садова,1",
    "8,Святошинський,вулиця,Садова,2",
    "9,Дніпровський,провулок,Сновський,4",
    "10,null,вулиця,Безрайонна,1",
    "11,Оболонський,вулиця,null,null",
]
# Row numbers as in the real file: two title rows, a header row, data from row 4.
REGISTRY_2021_ROWS = {
    1: ["Реєстр вулиць міста Києва"],
    2: ["№ п/п", "Код", "Найменування", "Категорія", "Район"],
    3: [""] * 10 + ["Найменування об'єкта", "Категорія (тип) об'єкта"],
    4: ["1", "10300", "Августина Волошина", "вулиця", "Солом’янський"]
    + [""] * 5
    + ["Галана Ярослава", "вулиця"],
    5: ["2", "10411", "Академіка Булаховського", "вулиця", "Святошинський"],
    6: ["3", "10500", "Деснянська", "вулиця", "Деснянський, Дніпровський"],
    7: ["4", "10600", "Зоряна", "вулиця", 'Оболонський (КДТ "Чорнобилець")'],
}


def write_register(path: Path) -> Path:
    path.write_text("﻿" + "\n".join([REGISTER_HEADER, *REGISTER_ROWS]) + "\n", "utf-8")
    return path


def write_xlsx(path: Path, rows: dict[int, list[str]]) -> Path:
    """A minimal one-sheet .xlsx with shared strings, like the vendored 2021 registry."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    strings: list[str] = []
    xml_rows = []
    for number, cells in rows.items():
        xml_cells = []
        for col, value in enumerate(cells):
            if value:
                strings.append(value)
                ref = f"{chr(ord('A') + col)}{number}"
                xml_cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
        xml_rows.append(f'<row r="{number}">{"".join(xml_cells)}</row>')
    sheet = f"<worksheet {ns}><sheetData>{''.join(xml_rows)}</sheetData></worksheet>"
    shared = "".join(f"<si><t>{escape(s)}</t></si>" for s in strings)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{shared}</sst>")
    return path


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> object:
    tmp = tmp_path_factory.mktemp("street_bank")
    register = write_register(tmp / "register.csv")
    registry = write_xlsx(tmp / "streets_2021.xlsx", REGISTRY_2021_ROWS)
    return build.build_index(register, registry).index


def entry(label: str, index: object) -> dict[str, object]:
    return build.entry(build.decide(label, index))


def test_build_index_counts_source_rows(tmp_path: Path) -> None:
    register = write_register(tmp_path / "register.csv")
    registry = write_xlsx(tmp_path / "streets_2021.xlsx", REGISTRY_2021_ROWS)

    built = build.build_index(register, registry)

    assert (built.register_rows, built.registry_rows) == (len(REGISTER_ROWS), 4)


def test_read_xlsx_rows_keeps_row_numbers_and_columns(tmp_path: Path) -> None:
    rows = dict(
        build.read_xlsx_rows(write_xlsx(tmp_path / "t.xlsx", {1: ["a"], 4: ["", "b", "c"]}))
    )

    assert rows == {1: ["a"], 4: ["", "b", "c"]}


def test_exact_typed_match_is_auto(index: object) -> None:
    assert entry("вул. Пчілки Олени", index) == {
        "b": "L",
        "s": "auto",
        "d": ["Дніпровський"],
    }


def test_street_type_decides_between_namesakes(index: object) -> None:
    assert entry("вул. Спортивна", index)["b"] == "L"
    assert entry("пл. Спортивна", index)["b"] == "R"


def test_comma_separated_districts_on_one_bank_are_auto(index: object) -> None:
    assert entry("просп. Берестейський", index) == {
        "b": "R",
        "s": "auto",
        "d": ["Святошинський", "Солом'янський", "Шевченківський"],
    }


def test_namesakes_on_both_banks_are_ambiguous(index: object) -> None:
    assert entry("вул. Українки Лесі", index) == {
        "b": None,
        "s": "ambiguous",
        "d": ["Деснянський", "Подільський"],
    }


def test_former_name_from_2021_registry_is_auto(index: object) -> None:
    decision = build.decide("вул. Галана Ярослава", index)

    assert decision.match.level == "former"
    assert build.entry(decision) == {"b": "R", "s": "auto", "d": ["Солом'янський"]}


def test_hint_wins_over_ambiguous_name(index: object) -> None:
    assert entry("вул. Садова", index)["s"] == "ambiguous"
    assert entry("вул. Садова (Осокорки)", index) == {"b": "L", "s": "hint", "d": ["Дарницький"]}
    assert entry("Святош.р-н,Садова", index) == {"b": "R", "s": "hint", "d": ["Святошинський"]}


def test_hint_decides_even_without_a_name_match(index: object) -> None:
    decision = build.decide("вул. Садова 55 (Осокорки)", index)

    assert decision.match.level == "none"
    assert build.entry(decision) == {"b": "L", "s": "hint", "d": ["Дарницький"]}


def test_conflicting_hints_are_ambiguous(index: object) -> None:
    assert entry("Дарницький р-н, вул. Садова (Жуляни)", index)["s"] == "ambiguous"


def test_outside_kyiv_proposes_the_side(index: object) -> None:
    assert entry("Святош.р-н,Садова 3,Коцюбинське", index) == {"b": "R", "s": "outside", "d": []}


def test_subset_and_fuzzy_matches_need_review(index: object) -> None:
    subset = build.decide("вул. Булаховського", index)
    fuzzy = build.decide("вул. Деснянськая", index)

    assert (subset.match.level, build.entry(subset)["s"], subset.bank) == ("subset", "review", "R")
    assert (fuzzy.match.level, build.entry(fuzzy)["s"], fuzzy.bank) == ("fuzzy", "review", "L")


def test_unknown_street_is_unmatched(index: object) -> None:
    assert entry("вул. Неіснуюча", index) == {"b": None, "s": "unmatched", "d": []}


def test_district_with_annotation_still_counts(index: object) -> None:
    assert entry("вул. Зоряна", index) == {"b": "R", "s": "auto", "d": ["Оболонський"]}


def test_rows_without_district_or_name_are_skipped(index: object) -> None:
    assert entry("вул. Безрайонна", index)["s"] == "unmatched"


def test_decide_all_applies_overrides_and_keys_by_clean_label(index: object) -> None:
    overrides = {
        "остр.  Труханів": build.Override(bank="L", district=None, note="island"),
        "пров. Совський": build.Override(bank=None, district=None, note="wrong fuzzy match"),
    }
    labels = ["остр.  Труханів", "остр. Труханів", "пров. Совський", "пров. Сновський"]

    decisions, unused = build.decide_all(labels, index, overrides)

    assert sorted(decisions) == ["остр. Труханів", "пров. Сновський", "пров. Совський"]
    assert build.entry(decisions["остр. Труханів"]) == {"b": "L", "s": "override", "d": []}
    assert build.entry(decisions["пров. Совський"]) == {"b": None, "s": "unmatched", "d": []}
    assert build.entry(decisions["пров. Сновський"])["s"] == "auto"
    assert unused == []


def test_decide_all_reports_unused_overrides(index: object) -> None:
    overrides = {"вул. Зникла": build.Override(bank="R", district=None, note="")}

    _, unused = build.decide_all(["вул. Спортивна"], index, overrides)

    assert unused == ["вул. Зникла"]


def test_sibling_hint_suggests_bank_for_review_only(index: object) -> None:
    decisions, _ = build.decide_all(["вул. Садова", "вул. Садова (Осокорки)"], index, {})

    plain = decisions["вул. Садова"]
    assert plain.suggested_bank == "R"
    assert build.entry(plain) == {
        "b": None,
        "s": "ambiguous",
        "d": ["Дарницький", "Святошинський"],
    }


def test_review_rows_list_uncertain_labels_and_contradicted_hints(index: object) -> None:
    labels = [
        "вул. Спортивна",
        "вул. Садова",
        "вул. Садова (Осокорки)",  # the hint picks one of the namesakes: fine
        "вул. Спортивна (Жуляни)",  # the hint's bank has no namesake: review
        "вул. Неіснуюча",
    ]
    decisions, _ = build.decide_all(labels, index, {})

    rows = build.review_rows(decisions, {"вул. Садова": {"yasno", "dtek"}})

    assert [(row[0], row[1]) for row in rows] == [
        ("вул. Спортивна (Жуляни)", "hint"),
        ("вул. Садова", "ambiguous"),
        ("вул. Неіснуюча", "unmatched"),
    ]
    assert dict(zip(build.REVIEW_COLUMNS, rows[1], strict=True)) | {"matched": ""} == {
        "label": "вул. Садова",
        "status": "ambiguous",
        "bank": "",
        "level": "exact",
        "candidate_districts": "Дарницький,Святошинський",
        "sources": "reg",
        "matched": "",
        "hints": "",
        "name_conflict": "",
        "suggested_bank": "R",
        "lists": "dtek,yasno",
        "note": "",
    }


def test_load_overrides_validates_bank_and_district(tmp_path: Path) -> None:
    path = tmp_path / "overrides.json"
    path.write_text(
        json.dumps({"парк Дружби народів": {"bank": "L", "district": "Деснянський", "note": "x"}}),
        "utf-8",
    )
    assert build.load_overrides(path) == {
        "парк Дружби народів": build.Override(bank="L", district="Деснянський", note="x")
    }

    path.write_text(
        json.dumps({"x": {"bank": "R", "district": "Деснянський", "note": ""}}), "utf-8"
    )
    with pytest.raises(ValueError, match="Деснянський"):
        build.load_overrides(path)

    path.write_text(json.dumps({"x": {"bank": "left", "district": None, "note": ""}}), "utf-8")
    with pytest.raises(ValueError, match="bank"):
        build.load_overrides(path)


@pytest.mark.parametrize(
    ("etag", "expected"),
    [
        (
            '"8a576bea4c8271cf997005515f679e16:dtagent10345260810170330gJap"',
            "8a576bea4c8271cf997005515f679e16",
        ),
        ('"8A576BEA4C8271CF997005515F679E16"', "8a576bea4c8271cf997005515f679e16"),
        ('W/"8a576bea4c8271cf997005515f679e16"', "8a576bea4c8271cf997005515f679e16"),
        ('"8a576bea4c8271cf997005515f679e16-3"', None),  # multipart upload: not a file MD5
        ('"abc"', None),
        (None, None),
    ],
)
def test_etag_md5(etag: str | None, expected: str | None) -> None:
    assert build.etag_md5(etag) == expected


def test_render_json_is_sorted_one_street_per_line() -> None:
    streets = {
        "вул. Б": {"b": "R", "s": "auto", "d": ["Печерський"]},
        "вул. А": {"b": None, "s": "unmatched", "d": []},
    }

    text = build.render_json({"note": "м"}, streets)

    assert json.loads(text) == {"meta": {"note": "м"}, "streets": streets}
    street_lines = [line for line in text.splitlines() if line.startswith('    "вул.')]
    assert [line.split('"')[1] for line in street_lines] == ["вул. А", "вул. Б"]
    assert text == build.render_json({"note": "м"}, dict(reversed(streets.items())))
