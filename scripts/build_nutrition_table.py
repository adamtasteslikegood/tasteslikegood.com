"""Build services/nutrition/data/fdc_foods.json from the pinned FoodData Central files (KAN-424).

The app does not ship the 80 MB of USDA CSV. This script reads the two pinned
downloads, checks each against its SHA-256, and writes only the foods the
ingredient map names: description, data type, release, per-100 g nutrients and
household portions, copied without change. Nothing calls FoodData Central at
run time.

    uv run python scripts/build_nutrition_table.py            # rebuild
    uv run python scripts/build_nutrition_table.py --check    # fail if the committed file differs

The zips are downloaded to --cache (default ~/.cache/tlg-fdc) when missing.
Pinned Branded records are not built: they are committed by hand in
branded_foods.json.
"""

import argparse
import csv
import hashlib
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Iterator

DATA_DIR = Path(__file__).resolve().parents[1] / "services" / "nutrition" / "data"
OUTPUT = DATA_DIR / "fdc_foods.json"
INGREDIENT_MAP = DATA_DIR / "ingredient_map.json"
BRANDED = DATA_DIR / "branded_foods.json"
BASE_URL = "https://fdc.nal.usda.gov/fdc-datasets/"

# The pin: a file that does not match its checksum is not read.
SOURCES: list[dict[str, str]] = [
    {
        "dataset": "USDA FoodData Central, SR Legacy",
        "release": "2018-04",
        "data_type": "sr_legacy_food",
        "file": "FoodData_Central_sr_legacy_food_csv_2018-04.zip",
        "sha256": "b80817294b8850530aaedf2e515c02593b1824f763a0ff356e5c2081643e6fd0",
    },
    {
        "dataset": "USDA FoodData Central, Foundation Foods",
        "release": "2026-10",
        "data_type": "foundation_food",
        "file": "FoodData_Central_foundation_food_csv_2026-10-29.zip",
        "sha256": "c3158a5d1b758f56ef20ec76d93603d2bf872e739d51f5f3079e3ef46181351a",
    },
]
LICENCE = "CC0 1.0 Universal (public domain)"
CITATION = (
    "U.S. Department of Agriculture, Agricultural Research Service. "
    "FoodData Central, 2019. fdc.nal.usda.gov."
)

# Our field -> FoodData Central nutrient ids, first one present wins. Energy
# falls back to the Atwater values because most Foundation Foods carry only
# those; fiber and sugars fall back to the ids Foundation Foods use.
NUTRIENT_IDS: dict[str, tuple[int, ...]] = {
    "kcal": (1008, 2047, 2048),
    "protein_g": (1003,),
    "fat_g": (1004, 1085),
    "saturated_fat_g": (1258,),
    "carbohydrate_g": (1005,),
    "fiber_g": (1079, 2033),
    "sugars_g": (2000, 1063),
    "sodium_mg": (1093,),
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pinned_zip(source: dict[str, str], cache: Path) -> Path:
    path = cache / source["file"]
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        print(f"downloading {source['file']}", file=sys.stderr)
        urllib.request.urlretrieve(BASE_URL + source["file"], path)  # noqa: S310
    actual = _sha256(path)
    if actual != source["sha256"]:
        raise SystemExit(f"{path}: SHA-256 {actual} is not the pinned {source['sha256']}")
    return path


def _rows(archive: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    member = next(n for n in archive.namelist() if n.endswith("/" + name))
    with archive.open(member) as handle:
        yield from csv.DictReader(io.TextIOWrapper(handle, encoding="utf-8", newline=""))


def _number(text: str) -> str:
    return f"{float(text):g}"


def _portion_label(row: dict[str, str], units: dict[str, str]) -> str:
    unit = units.get(row["measure_unit_id"], "")
    if unit == "undetermined":
        unit = ""
    parts = [unit, row["modifier"].strip() or row["portion_description"].strip()]
    text = " ".join(part for part in parts if part)
    return f"{_number(row['amount'])} {text}" if row["amount"] else text


def wanted_ids() -> set[str]:
    foods = json.loads(INGREDIENT_MAP.read_text(encoding="utf-8"))["foods"]
    branded = json.loads(BRANDED.read_text(encoding="utf-8"))["foods"]
    supplemental = json.loads((DATA_DIR / "supplemental_foods.json").read_text(encoding="utf-8"))
    return (
        {str(food["fdc_id"]) for food in foods.values()} - set(branded) - set(supplemental["foods"])
    )


def build(cache: Path) -> dict[str, Any]:
    wanted = wanted_ids()
    foods: dict[str, dict[str, Any]] = {}
    for source in SOURCES:
        with zipfile.ZipFile(_pinned_zip(source, cache)) as archive:
            found: dict[str, dict[str, Any]] = {}
            for row in _rows(archive, "food.csv"):
                if row["fdc_id"] in wanted and row["data_type"] == source["data_type"]:
                    found[row["fdc_id"]] = {
                        "description": row["description"],
                        "data_type": source["data_type"],
                        "release": source["release"],
                        "per_100g": {},
                        "portions": [],
                    }
            raw: dict[str, dict[int, float]] = {fdc_id: {} for fdc_id in found}
            for row in _rows(archive, "food_nutrient.csv"):
                if row["fdc_id"] in raw and row["amount"] != "":
                    raw[row["fdc_id"]][int(row["nutrient_id"])] = float(row["amount"])
            units = {row["id"]: row["name"] for row in _rows(archive, "measure_unit.csv")}
            portions: dict[str, list[tuple[int, dict[str, Any]]]] = {k: [] for k in found}
            for row in _rows(archive, "food_portion.csv"):
                if row["fdc_id"] in found and row["gram_weight"]:
                    portions[row["fdc_id"]].append(
                        (
                            int(row["seq_num"] or 0),
                            {
                                "label": _portion_label(row, units),
                                "g": float(row["gram_weight"]),
                            },
                        )
                    )
            for fdc_id, food in found.items():
                for field, ids in NUTRIENT_IDS.items():
                    nutrient_id = next((i for i in ids if i in raw[fdc_id]), None)
                    if nutrient_id is None:
                        continue
                    food["per_100g"][field] = raw[fdc_id][nutrient_id]
                    if field == "kcal" and nutrient_id != ids[0]:
                        food["energy_nutrient_id"] = nutrient_id
                food["portions"] = [p for _, p in sorted(portions[fdc_id], key=lambda x: x[0])]
            foods.update(found)
    missing = sorted(wanted - set(foods), key=int)
    if missing:
        raise SystemExit(f"not in the pinned files: {', '.join(missing)}")
    return {
        "about": (
            "Built by scripts/build_nutrition_table.py from the pinned FoodData Central "
            "files. Do not edit by hand: change ingredient_map.json and rebuild."
        ),
        "licence": LICENCE,
        "citation": CITATION,
        "sources": SOURCES,
        "foods": {fdc_id: foods[fdc_id] for fdc_id in sorted(foods, key=int)},
    }


def render(table: dict[str, Any]) -> str:
    return json.dumps(table, indent=1, ensure_ascii=False, sort_keys=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "tlg-fdc")
    parser.add_argument("--check", action="store_true", help="compare, do not write")
    args = parser.parse_args()
    text = render(build(args.cache))
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != text:
            print(f"{OUTPUT} is not what the pinned files and the map produce", file=sys.stderr)
            return 1
        print(f"{OUTPUT.name} matches the pinned files")
        return 0
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUTPUT} ({len(text) / 1024:.0f} KB, {len(wanted_ids())} foods)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
