"""The declared tables behind the nutrition calculation (KAN-424), loaded once.

Everything the calculation knows is in ``data/``:

- ``fdc_foods.json``: the foods used, copied from the pinned FoodData Central
  files by ``scripts/build_nutrition_table.py``.
- ``branded_foods.json``: the few Branded records pinned by hand.
- ``supplemental_foods.json``: the separately sourced aquafaba record.
- ``ingredient_map.json``: which ingredient names mean which food, the
  declared stand-ins, and the weight of a cup or of one item of each food.
- ``units.json``: the unit conversion table.
- ``vague_amounts.json``: what "a pinch" or "to taste" counts as.

A name, unit or portion that is not declared there does not resolve, and the
recipe emits no nutrition.
"""

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_FILES = (
    "fdc_foods.json",
    "branded_foods.json",
    "supplemental_foods.json",
    "ingredient_map.json",
    "units.json",
    "vague_amounts.json",
)
NUTRIENTS = (
    "kcal",
    "protein_g",
    "fat_g",
    "saturated_fat_g",
    "carbohydrate_g",
    "fiber_g",
    "sugars_g",
    "sodium_mg",
)
FOOD_GROUPS = frozenset({"salt", "oil", "herb_or_spice"})
PREPARATIONS = frozenset({"dry", "cooked", "raw", "canned", "drained"})
PORTION_STATES = {"volume": "drained", "count": "oven_ready"}

_PARENTHESES = re.compile(r"\([^)]*\)")
_NOT_WORD = re.compile(r"[^a-z0-9&'%]+")
_PORTION_AMOUNT = re.compile(r"^(\d+(?:\.\d+)?) (.+)$")
# A FoodData Central portion that states a volume: "1 cup", "2 tbsp, chopped".
_VOLUME_PORTION = re.compile(
    r"^(cups?|tbsp|tablespoons?|tsp|teaspoons?|fl oz|milliliters?)(?![a-z])", re.IGNORECASE
)
# With no "volume" declared for a food, its own unqualified portions are used:
# each one for its own unit, and the first of them for every other volume.
# A unit that states its own weight: "block (14 oz)", "can (400 g)".
_STATED_WEIGHT = re.compile(r"^[a-z]+ \((\d+(?:\.\d+)?) ?([a-z]+)\)$")
_AUTO_VOLUME_LABELS = {
    "1 cup": "cup",
    "1 tbsp": "tbsp",
    "1 tablespoon": "tbsp",
    "1 tsp": "tsp",
    "1 teaspoon": "tsp",
    "1 fl oz": "fl oz",
}


class TableError(ValueError):
    """A declared table refers to something that is not there."""


@dataclass(frozen=True)
class Unit:
    kind: str  # "weight", "volume", "count" or "vague"
    name: str
    factor: float = 0.0  # grams for a weight, millilitres for a volume

    @property
    def is_can(self) -> bool:
        return self.name.partition(" ")[0] in {"can", "cans", "tin", "tins"}


@dataclass(frozen=True)
class Food:
    key: str
    fdc_id: str
    label: str
    group: Optional[str]
    data_type: str
    description: str
    dataset: str
    per_100g: Mapping[str, float]
    grams_per_ml: Optional[float]
    grams_per_ml_from: Optional[str]
    volume_grams: Mapping[str, float]
    portions: Mapping[str, float]
    portions_from: Mapping[str, str]
    product: Optional[str] = None
    preparation: Optional[str] = None
    portion_state: Mapping[str, str] = field(default_factory=dict)
    # The drained food's key, and the share of a listed can weight that is eaten
    # (None when no source states it: a drained line by weight then has no answer).
    drained_food: Optional[str] = None
    drained_share: Optional[float] = None
    per_100ml: Optional[Mapping[str, float]] = None
    cup_ml: Optional[float] = None

    @property
    def canned(self) -> bool:
        return self.preparation == "canned"


@dataclass(frozen=True)
class Match:
    food: Food
    stand_in: bool


@dataclass(frozen=True)
class VagueRule:
    rule_id: str
    units: frozenset[str]
    group: str
    amount: Optional[float]  # None: the line counts as nothing
    unit: Optional[str]
    per: Optional[str]  # "each", "serving" or "line"


@dataclass(frozen=True)
class Tables:
    version: str
    units: Mapping[str, Unit]
    foods: Mapping[str, Food]
    names: Mapping[str, Match]
    not_food: frozenset[str]
    ignored_words: frozenset[str]
    vague_rules: tuple[VagueRule, ...]
    citation: str
    licence: str
    datasets: Mapping[str, str] = field(default_factory=dict)

    def unit(self, text: Any) -> Optional[Unit]:
        if not isinstance(text, str):
            return None
        cleaned = " ".join(text.lower().split())
        unit = self.units.get(cleaned)
        if unit is None:
            # "block (14 oz)": a container that states its own weight.
            stated = _STATED_WEIGHT.match(cleaned)
            weight = self.units.get(stated.group(2)) if stated else None
            if stated and weight is not None and weight.kind == "weight":
                factor = float(stated.group(1)) * weight.factor
                if math.isfinite(factor) and factor > 0:
                    return Unit("weight", cleaned, factor)
        return unit

    def normalise(self, name: Any) -> str:
        return normalise_name(name, self.ignored_words)

    def match(self, name: Any) -> Optional[Match]:
        return self.names.get(self.normalise(name))

    def is_not_food(self, name: Any) -> bool:
        return self.normalise(name) in self.not_food


def normalise_name(name: Any, ignored_words: frozenset[str] = frozenset()) -> str:
    """An ingredient name as the map spells it: lower case, no brackets, no accents."""
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKD", name)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = _NOT_WORD.sub(" ", _PARENTHESES.sub(" ", text))
    return " ".join(word for word in text.split() if word not in ignored_words)


def _read(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
    return loaded


def _version() -> str:
    digest = hashlib.sha256()
    for name in DATA_FILES:
        digest.update(name.encode("utf-8"))
        digest.update((DATA_DIR / name).read_bytes())
    return digest.hexdigest()[:16]


def _units(raw: dict[str, Any]) -> dict[str, Unit]:
    units: dict[str, Unit] = {}

    def add(alias: str, unit: Unit) -> None:
        if alias in units:
            raise TableError(f"unit alias {alias!r} is declared twice")
        units[alias] = unit

    for name, spec in raw["weight"].items():
        for alias in spec["aliases"]:
            add(alias, Unit("weight", name, float(spec["grams"])))
    for name, spec in raw["volume"].items():
        for alias in spec["aliases"]:
            add(alias, Unit("volume", name, float(spec["ml"])))
    for kind in ("count", "vague"):
        for name, aliases in raw[kind].items():
            for alias in aliases:
                add(alias, Unit(kind, name))
    return units


def _split_portion(label: str) -> tuple[float, str]:
    found = _PORTION_AMOUNT.match(label)
    return (float(found.group(1)), found.group(2)) if found else (1.0, label)


def _portion_grams(key: str, record: dict[str, Any], label: str) -> float:
    for portion in record["portions"]:
        if portion["label"] == label:
            return float(portion["g"])
    known = ", ".join(repr(p["label"]) for p in record["portions"]) or "none"
    raise TableError(f"{key}: no portion {label!r} on record {record['fdc_id']} (has {known})")


def _own_volumes(record: dict[str, Any]) -> dict[str, float]:
    """The food's unqualified volume portions: grams in one cup, one tbsp, one tsp."""
    found: dict[str, float] = {}
    for portion in record["portions"]:
        unit_name = _AUTO_VOLUME_LABELS.get(portion["label"])
        if unit_name and unit_name not in found:
            found[unit_name] = float(portion["g"])
    return found


def _density(
    key: str, record: dict[str, Any], spec: Any, units: Mapping[str, Unit]
) -> tuple[Optional[float], Optional[str]]:
    """Grams per millilitre for one food, and where the figure comes from."""
    if isinstance(spec, dict):
        unit = units.get(spec["unit"])
        if unit is None or unit.kind != "volume":
            raise TableError(f"{key}: volume unit {spec['unit']!r} is not a declared volume")
        grams = float(spec["g"])
        return grams / unit.factor, f"1 {unit.name} = {grams:g} g ({spec['source']})"
    if spec is None:
        labels = {p["label"] for p in record["portions"]}
        spec = next((label for label in _AUTO_VOLUME_LABELS if label in labels), None)
        if spec is None:
            return None, None
    grams = _portion_grams(key, record, spec)
    amount, rest = _split_portion(spec)
    found = _VOLUME_PORTION.match(rest)
    unit = units.get(found.group(1).lower()) if found else None
    if unit is None or unit.kind != "volume":
        raise TableError(f"{key}: portion {spec!r} does not state a volume")
    source = record.get("dataset", "FoodData Central portion")
    return grams / (amount * unit.factor), f"{spec} = {grams:g} g ({source})"


def _food(
    key: str,
    spec: dict[str, Any],
    records: Mapping[str, dict[str, Any]],
    units: Mapping[str, Unit],
    datasets: Mapping[str, str],
) -> Food:
    fdc_id = str(spec["fdc_id"])
    record = records.get(fdc_id)
    if record is None:
        raise TableError(f"{key}: FDC {fdc_id} is in neither food table")
    record = {**record, "fdc_id": fdc_id}
    group = spec.get("group")
    if group is not None and group not in FOOD_GROUPS:
        raise TableError(f"{key}: unknown group {group!r}")
    state = spec.get("preparation")
    portion_state = spec.get("portion_state", {})
    if state is not None and state not in PREPARATIONS:
        raise TableError(f"{key}: unknown preparation {state!r}")
    for kind, basis in portion_state.items():
        if kind not in PORTION_STATES or basis != PORTION_STATES[kind]:
            raise TableError(f"{key}: unknown portion preparation {kind!r}: {basis!r}")
    per_ml = record.get("per_100ml")
    per_g = record.get("per_100g", {})
    nutrients = per_ml if per_ml is not None else per_g
    if "kcal" not in nutrients:
        raise TableError(f"{key}: FDC {fdc_id} has no energy value")
    grams_per_ml, density_from = _density(key, record, spec.get("volume"), units)
    portions: dict[str, float] = {}
    portions_from: dict[str, str] = {}
    for unit_name, ref in (spec.get("portions") or {}).items():
        unit = units.get(unit_name)
        if unit is None or unit.kind != "count" or unit.name != unit_name:
            raise TableError(f"{key}: {unit_name!r} is not a declared count unit")
        if isinstance(ref, dict):
            portions[unit_name] = float(ref["g"])
            portions_from[unit_name] = f"{ref['g']:g} g ({ref['source']})"
        else:
            amount, _ = _split_portion(ref)
            grams = _portion_grams(key, record, ref)
            portions[unit_name] = grams / amount
            portions_from[unit_name] = f"{ref} = {grams:g} g (FoodData Central portion)"
    if record["data_type"] == "branded":
        dataset = f"FoodData Central Branded record {fdc_id}, published {record['published']}"
    elif "dataset" in record:
        dataset = record["dataset"]
    else:
        dataset = datasets[record["data_type"]]
    return Food(
        key=key,
        fdc_id=fdc_id,
        label=spec.get("label") or key.replace("_", " "),
        group=group,
        data_type=record["data_type"],
        description=record["description"],
        dataset=dataset,
        per_100g=dict(per_g),
        grams_per_ml=grams_per_ml,
        grams_per_ml_from=density_from,
        volume_grams={} if "volume" in spec else _own_volumes(record),
        portions=portions,
        portions_from=portions_from,
        product=record.get("product"),
        preparation=state,
        portion_state=portion_state,
        drained_food=(spec.get("drained") or {}).get("food"),
        drained_share=(spec.get("drained") or {}).get("share"),
        per_100ml=per_ml,
        cup_ml=float(record["cup_ml"]) if "cup_ml" in record else None,
    )


@lru_cache(maxsize=1)
def load_tables() -> Tables:
    """Read and cross-check every table. Raises TableError on a dangling reference."""
    fdc = _read("fdc_foods.json")
    branded = _read("branded_foods.json")
    supplemental = _read("supplemental_foods.json")
    ingredient_map = _read("ingredient_map.json")
    units = _units(_read("units.json"))
    datasets = {s["data_type"]: f"{s['dataset']} {s['release']}" for s in fdc["sources"]}
    records: dict[str, dict[str, Any]] = {
        **fdc["foods"],
        **branded["foods"],
        **supplemental["foods"],
    }
    ignored = frozenset(ingredient_map.get("ignored_words", []))

    foods: dict[str, Food] = {}
    names: dict[str, Match] = {}
    for key, spec in ingredient_map["foods"].items():
        food = _food(key, spec, records, units, datasets)
        foods[key] = food
        for stand_in, listed in (
            (False, spec.get("names", [])),
            (True, spec.get("stand_in_for", [])),
        ):
            for name in listed:
                normalised = normalise_name(name, ignored)
                if not normalised or normalised in names:
                    raise TableError(f"{key}: name {name!r} is empty or already mapped")
                names[normalised] = Match(food, stand_in)
    for food in foods.values():
        if food.drained_food is None:
            continue
        share = food.drained_share
        if (
            not food.canned
            or food.drained_food not in foods
            or foods[food.drained_food].preparation != "drained"
            or (share is not None and not 0 < share <= 1)
        ):
            raise TableError(f"{food.key}: drained form {food.drained_food!r} is not declared")
    not_food = frozenset(normalise_name(n, ignored) for n in ingredient_map.get("not_food", []))
    if not_food & names.keys():
        raise TableError(f"both a food and not a food: {sorted(not_food & names.keys())}")

    rules: list[VagueRule] = []
    for raw in _read("vague_amounts.json")["rules"]:
        counts_as = raw["counts_as"]
        for unit_name in raw["units"]:
            if unit_name not in units or units[unit_name].kind != "vague":
                raise TableError(f"vague rule {raw['id']}: {unit_name!r} is not a vague unit")
        if raw["group"] not in FOOD_GROUPS:
            raise TableError(f"vague rule {raw['id']}: unknown group {raw['group']!r}")
        if counts_as is not None:
            target = units.get(counts_as["unit"])
            if target is None or target.kind not in ("weight", "volume"):
                raise TableError(f"vague rule {raw['id']}: {counts_as['unit']!r} is not a measure")
            if counts_as["per"] not in ("each", "serving", "line"):
                raise TableError(f"vague rule {raw['id']}: unknown per {counts_as['per']!r}")
        rules.append(
            VagueRule(
                rule_id=raw["id"],
                units=frozenset(raw["units"]),
                group=raw["group"],
                amount=float(counts_as["amount"]) if counts_as else None,
                unit=counts_as["unit"] if counts_as else None,
                per=counts_as["per"] if counts_as else None,
            )
        )
    return Tables(
        version=_version(),
        units=units,
        foods=foods,
        names=names,
        not_food=not_food,
        ignored_words=ignored,
        vague_rules=tuple(rules),
        citation=fdc["citation"],
        licence=fdc["licence"],
        datasets=datasets,
    )
