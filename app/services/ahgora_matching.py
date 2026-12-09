"""How the values FioGora wants are matched to what Ahgora has: locations and the options
of its forms. The sync, which finds the changes, and the robot, which applies them, use the
same rules: when they disagree, a change is found again after every run."""

import ast
import csv
import logging
import re
import unicodedata
from typing import Any, Iterable, Optional

from app.core.settings import settings

logger = logging.getLogger(__name__)

_LOCATION_SEPARATORS = re.compile(r"[|;]")


class NotInAhgora(Exception):
    """A value FioGora has to set does not exist in Ahgora (a typo, or not registered)."""


def fold(text: Any) -> str:
    """Upper case, without accents or repeated spaces: "Ponto  Fórum" -> "PONTO FORUM"."""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(text.split()).upper()


def parse_ahgora_locations(value: Any) -> list[str]:
    """Locations as the Ahgora export has them ("A|B"), as the database keeps them, or as
    the mapping lists them: a list literal "['A', 'B']", or separated by | or ;.
    Upper case and sorted."""
    if not isinstance(value, str):  # None, NaN
        return []
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        try:
            items = [str(item) for item in ast.literal_eval(value)]
        except Exception:
            items = [value]
    else:
        items = _LOCATION_SEPARATORS.split(value)
    return sorted(item.strip().upper() for item in items if item.strip())


def same_locations(expected: Iterable[str], actual: Iterable[str]) -> bool:
    return sorted(map(fold, expected)) == sorted(map(fold, actual))


def load_department_locations() -> dict[str, list[str]]:
    """Fiorilli department (upper case) -> its Ahgora locations, from
    data/mappings/department_to_location.csv."""
    path = settings.DATA_DIR / "mappings" / "department_to_location.csv"
    mapping: dict[str, list[str]] = {}
    if not path.exists():
        return mapping
    try:
        with open(path, encoding="latin1", newline="") as file:
            for row in csv.reader(file):
                if len(row) >= 2 and row[0].strip():
                    locations = parse_ahgora_locations(row[1])
                    if locations:
                        mapping[row[0].strip().upper()] = locations
    except Exception as e:
        logger.warning(f"Could not read department_to_location.csv: {e}")
    return mapping


def pick_option(options: list[str], value: str) -> Optional[int]:
    """Index of the option that is the value, ignoring case, accents and spacing; failing
    that, of the only option that contains it. None when there is no such option, or more
    than one contains it: picking one of them would set the wrong value without a word."""
    wanted = fold(value)
    if not wanted:
        return None
    folded = [fold(option) for option in options]
    if wanted in folded:
        return folded.index(wanted)
    containing = [index for index, option in enumerate(folded) if wanted in option]
    return containing[0] if len(containing) == 1 else None


def plan_location_clicks(
    labels: list[tuple[str, bool]], targets: list[str]
) -> list[int]:
    """Which checkboxes of Ahgora's location list ((text, checked) pairs) to click so that
    exactly the target locations end up checked. Raises NotInAhgora, before anything is
    clicked, when a target is not in the list: unchecking the others would leave the
    employee without a location."""
    texts = [text for text, _ in labels]
    chosen = set()
    missing = []
    for target in targets:
        index = pick_option(texts, target)
        if index is None:
            missing.append(target)
        else:
            chosen.add(index)
    if missing:
        raise NotInAhgora(
            "Localização "
            + ", ".join(f"'{location}'" for location in missing)
            + " não existe no Ahgora: confira o department_to_location.csv"
        )
    return [
        index
        for index, (_, checked) in enumerate(labels)
        if (index in chosen) != checked
    ]
