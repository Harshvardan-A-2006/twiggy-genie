"""Guardrails: the single place that decides whether a person may eat a dish.

Search, menus, add_to_cart, preview_order and place_order all call `why_blocked`.
"""
from .errors import TwiggyError

ALLERGENS = ("peanut", "tree_nut", "dairy", "gluten", "soy", "egg", "shellfish")
DIETS = ("veg", "jain", "eggetarian", "nonveg")

_ALLERGEN_WORDS = {
    "peanut": ["peanut", "groundnut", "moongfali", "mungfali"],
    "tree_nut": ["tree nut", "treenut", "cashew", "almond", "walnut", "pistachio", "kaju", "badam"],
    "dairy": ["dairy", "milk", "lactose", "cheese", "butter", "ghee", "doodh"],
    "gluten": ["gluten", "wheat", "maida"],
    "soy": ["soy", "soya"],
    "egg": ["egg", "anda"],
    "shellfish": ["shellfish", "prawn", "shrimp", "crab", "lobster", "jhinga"],
}
# "nuts" alone is ambiguous, so take the safe reading.
_NUTS = {"nut": ["peanut", "tree_nut"]}
ALLERGEN_WORDS = {w: [a] for a, words in _ALLERGEN_WORDS.items() for w in words} | _NUTS

_DIET_ALIASES = {
    "vegetarian": "veg", "non-veg": "nonveg", "non_veg": "nonveg", "non veg": "nonveg",
    "nonvegetarian": "nonveg", "non-vegetarian": "nonveg", "egg": "eggetarian",
}


def normalise_diet(diet: str) -> str:
    key = diet.strip().lower()
    key = _DIET_ALIASES.get(key, key)
    if key not in DIETS:
        raise TwiggyError("INVALID_DIET", f"diet must be one of {', '.join(DIETS)}", 422)
    return key


def normalise_allergens(values: list[str]) -> list[str]:
    """Map 'peanuts', 'Milk', 'tree nuts' to the dataset's names.

    An allergen we cannot check is rejected: accepting it silently would be a false promise of safety.
    """
    found: set[str] = set()
    for value in values:
        key = value.strip().lower().replace("_", " ").replace("-", " ")
        if not key or key == "none":
            continue
        match = ALLERGEN_WORDS.get(key) or ALLERGEN_WORDS.get(key.removesuffix("s"))
        if match is None:
            raise TwiggyError("UNKNOWN_ALLERGEN",
                              f"Twiggy has no data for '{value}'. Known allergens: {', '.join(ALLERGENS)}", 422)
        found.update(match)
    return sorted(found)


def diet_allows(diet: str, dish) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if diet == "jain":
        return dish.veg_type == "veg" and dish.jain_friendly
    return dish.veg_type == "veg"


def why_blocked(dish, diets: list[str], allergens: list[str]) -> tuple[str, str] | None:
    """Return (code, reason) if the dish breaks any diet or contains any allergen, else None."""
    clash = [a for a in dish.allergens if a in allergens]
    if clash:
        return "ALLERGEN_BLOCKED", f"{dish.name} contains {', '.join(clash).replace('_', ' ')}, which this user avoids"
    for diet in diets:
        if not diet_allows(diet, dish):
            kind = {"nonveg": "non-vegetarian", "egg": "made with egg", "veg": "not Jain-friendly"}[dish.veg_type]
            return "DIET_BLOCKED", f"{dish.name} is {kind}, which does not fit a {diet} diet"
    return None
