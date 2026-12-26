"""What did the user ask for, and should Genie ask, act or confirm?

This is plain code, not a prompt, so the decision is the same whichever model is answering.
Understands English and common Hinglish.
"""
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from .. import catalog
from ..rules import ALLERGEN_WORDS

NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "ek": 1, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "dozen": 12}
_NUM = r"(\d{1,3}|" + "|".join(NUMBER_WORDS) + ")"

HINGLISH = re.compile(r"\b(kuch|mujhe|chahiye|haan|haa|nahi|nahin|mat|karo|kardo|kar do|khana|bhookh|teekha|tikha|"
                      r"accha|achha|sasta|wala|wali|bina|mera|meri|kahan|batao|bhejo|manga|mangao|ke andar|se kam)\b")

_YES = (r"yes|yeah|yep|yup|ya|sure|ok|okay|confirm|confirmed|go ahead|place it|place the order|order it|do it|"
        r"sounds good|looks good|perfect|haan|haa|ha|ji|theek hai|thik hai|kar do|kardo|order kar do|bilkul")
YES = re.compile(rf"^(?:(?:{_YES}|please|pls|thanks|now|ji|that)\b[\s,.!]*)+$")
NO = re.compile(r"^(no|nope|nah|don'?t|do not|cancel that|not now|stop|nahi|nahin|mat karo|rehne do)\b(?! \w+ (?:nut|egg))")

# Words that make a request vague when nothing else in it is concrete.
VAGUE = re.compile(r"\b(something|anything|food|hungry|eat|nice|good|tasty|surprise|whatever|order|dinner|lunch|"
                   r"breakfast|snack|kuch|khana|bhookh|accha|achha)\b")
GREETING = re.compile(r"^(hi|hii+|hello|hey|namaste|good (morning|afternoon|evening)|thanks|thank you)\b[\s!.a-z]{0,12}$")
CUISINE_WORDS = {
    "south indian": "South Indian", "north indian": "North Indian", "punjabi": "North Indian",
    "chinese": "Chinese", "indo chinese": "Chinese", "street food": "Street Food", "chaat": "Street Food",
    "healthy": "Healthy", "light": "Healthy", "halka": "Healthy", "seafood": "Seafood", "biryani": "Biryani",
    "dessert": "Desserts", "sweet": "Desserts", "meetha": "Desserts", "mithai": "Desserts"}


@dataclass
class Request:
    text: str
    hinglish: bool = False
    dessert_ok: bool = False       # don't answer "dinner" with a sweet
    dish: str = ""                 # words that name a dish in the catalogue
    cuisine: str | None = None
    restaurant: str = ""           # "from <restaurant>"
    quantity: int | None = None
    max_total: int | None = None
    max_eta: int | None = None
    min_rating: float | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    cheap: bool = False
    diet: str | None = None
    avoid: list[str] = field(default_factory=list)

    def is_concrete(self) -> bool:
        """Is there anything here to search for?"""
        return bool(self.dish or self.cuisine or self.restaurant or self.max_total or self.max_eta or self.cheap
                    or self.min_spice is not None or self.max_spice is not None or self.diet or self.min_rating)


def _number(word: str) -> int:
    return int(word) if word.isdigit() else NUMBER_WORDS[word]


def parse(text: str) -> Request:
    t = " " + text.lower().replace("₹", " rs ").replace("’", "'") + " "
    r = Request(text=text, hinglish=bool(HINGLISH.search(t)))

    if m := re.search(r"(?:under|below|within|less than|max(?:imum)?|upto|up to|budget(?: of| is)?)\s*(?:rs\.?|inr|"
                      r"rupees)?\s*(\d{2,5})(?!\s*min)", t):
        r.max_total = int(m[1])
    elif m := re.search(r"(\d{2,5})\s*(?:rs|rupees|rupaye)?\s*(?:ke andar|se kam|tak|or less|max)\b", t):
        r.max_total = int(m[1])
    if m := re.search(r"(\d{1,3})\s*(?:min|mins|minutes|minute)\b", t):
        r.max_eta = int(m[1])
    elif re.search(r"\b(quick|fast|jaldi|asap)\b", t):
        r.max_eta = 35
    if m := re.search(r"(?:rated|rating)\s*(?:above|over|at least)?\s*(\d(?:\.\d)?)", t):
        r.min_rating = float(m[1])

    if re.search(r"\b(not (?:too |very )?spicy|less spicy|mild|no spice|non spicy|kam (?:teekha|tikha|mirchi))\b", t):
        r.max_spice = 1
    elif re.search(r"\b(spicy|hot|teekha|tikha|mirchi|chatpata)\b", t):
        r.min_spice = 4
    r.cheap = bool(re.search(r"\b(cheap|cheapest|sasta|affordable)\b", t))

    r.avoid = _avoided_allergens(t)
    if re.search(r"\bjain\b", t):
        r.diet = "jain"
    elif re.search(r"\bvegan\b", t):               # veg_type 'veg' may still contain dairy
        r.diet, r.avoid = "veg", sorted({*r.avoid, "dairy"})
    elif re.search(r"\b(vegetarian|pure veg|veg|shakahari)\b", t) and not re.search(r"\bnon[- ]?veg", t):
        r.diet = "veg"

    if m := re.search(r"\bfrom ([\w' ]+?)(?:,|\.|$| under| for| with|  )", t.rstrip() + "  "):
        r.restaurant = m[1].strip()
    named = t.replace(r.restaurant, " ") if r.restaurant else t
    # Allergy phrases name things to avoid, not things to eat.
    named = re.sub(r"\b(?:no|without|allergic to|bina|free from)\s+\w+|\w+[- ]free\b", " ", named)
    for word, cuisine in CUISINE_WORDS.items():
        if re.search(rf"\b{word}s?\b", named):
            r.cuisine = cuisine
            break
    words = [w for w in re.findall(r"[a-z]+", named)]
    vocabulary = catalog.DISH_WORDS - {"combo", "large", "regular", "special", "veg", "coastal"}
    r.dessert_ok = r.cuisine == "Desserts"
    r.dish = " ".join(w for w in words if (catalog.tokens(w) or {""}) <= vocabulary)

    if m := (re.search(rf"\b(?:make (?:it|that)|x|for)\s*{_NUM}\b(?!\s*(?:min|rs|rupees))", t)
             or re.search(rf"\b{_NUM}\s*(?:x|plates?|portions?)\b", t)
             or re.search(rf"\b(?:order|get|add|want|need|mangao|bhejo)(?: me| us)?\s+{_NUM}\s+[a-z]", t)
             or re.search(rf"^\s*{_NUM}\s+[a-z]{{3,}}", t)
             or re.search(rf"^\s*{_NUM}\s*$", t)):
        r.quantity = _number(m[1])
    elif re.search(r"\bdo (?:plate|" + "|".join(sorted(vocabulary)) + r")", t) or re.search(r"^\s*do kar ?do", t):  # Hinglish "do biryani" = two
        r.quantity = 2
    return r


def _avoided_allergens(t: str) -> list[str]:
    found: set[str] = set()
    for word, allergens in ALLERGEN_WORDS.items():
        w = rf"{word}(?:s|es)?"
        if (re.search(rf"\b(?:no|without|avoid|bina|not any)\s+(?:\w+\s+(?:or|and)\s+)?{w}\b", t)
                or re.search(rf"\b{w}[- ]free\b", t) or re.search(rf"\b{w} (?:allergy|se allergy|nahi|mat)\b", t)
                or re.search(rf"\ballergic to [\w ,]*\b{w}\b", t)):
            found.update(allergens)
    return sorted(found)


def merge(earlier: dict, now: Request) -> Request:
    """Combine an answer with the request it answers: 'something nice' + 'spicy, under 300'."""
    combined = asdict(now)
    for key, value in earlier.items():
        if key != "avoid" and not combined.get(key):
            combined[key] = value
    combined["avoid"] = sorted({*earlier.get("avoid", []), *now.avoid})
    combined["text"] = f"{earlier['text']} ({now.text})"
    return Request(**combined)


# --- Ask, act or confirm ----------------------------------------------------------------------------

EDIT = re.compile(r"\b(make (?:it|that)|swap|replace|change|instead|remove|delete|hatao|one more|ek aur|less|more|"
                  r"another|clear|empty)\b")
TRACK = re.compile(r"\b(track|status|where(?:'s| is) my|kahan|how long|when will)\b")
CANCEL = re.compile(r"\bcancel\b")
USUAL = re.compile(r"\b(usual|same as last|last time|again|phir se|wahi)\b")
SHOW_CART = re.compile(r"\b(?:show|view|see|what'?s in)\b.*\bcart\b|^\s*cart\s*$")
CHECKOUT = re.compile(r"\b(check ?out|preview|place (?:the|my) order|order (?:it|this|now))\b")
CHOICE = re.compile(r"\b(first|second|third|1st|2nd|3rd|1|2|3|pehla|dusra|teesra|that one|this one|either)\b")


def decide(text: str, state: dict, cart: dict) -> tuple[str, str]:
    """Return (action, question). Actions: confirm, decline, preview, greet, ask, act."""
    t = text.lower().strip().replace("’", "'")
    has_cart, has_options = bool(cart["items"]), bool(state.get("options"))
    request = parse(text)

    if YES.match(t):
        if state.get("pending"):
            return "confirm", ""
        if state.get("offered"):
            return "act", ""           # "yes" to "would you like one of these?"
        if has_cart:
            return "preview", ""       # a yes with nothing shown yet: show the preview, don't order
    if NO.match(t) and state.get("pending") and not request.is_concrete() and not EDIT.search(t):
        return "decline", ""
    if GREETING.match(t):
        return "greet", ""
    if CHECKOUT.search(t) and has_cart and not request.is_concrete():
        return "preview", ""
    if any(p.search(t) for p in (TRACK, CANCEL, USUAL, SHOW_CART)):
        return "act", ""
    if has_options and CHOICE.search(t):
        return "act", ""
    if request.is_concrete() or (EDIT.search(t) and has_cart):
        return "act", ""

    # Nothing to search for. Ask once; if the answer is still open ("anything"), choose something popular.
    if state.get("asked"):
        return "act", ""
    if EDIT.search(t) or request.quantity:
        if has_cart:
            return "act", ""
        return "ask", ("Kis dish ki baat kar rahe ho? Cart abhi khaali hai." if request.hinglish else
                       "Which dish do you mean? Your cart is empty right now.")
    if VAGUE.search(t) or len(t.split()) <= 2:
        return "ask", ("Kya mood hai: kuch teekha, halka khana, ya kuch meetha?" if request.hinglish else
                       "What are you in the mood for: something spicy, something light, or a dessert?")
    return "act", ""


WANTS_TO_CHOOSE = re.compile(r"\b(show|list|options|which|what|suggest|recommend|compare|dikhao|batao)\b|\?\s*$")


def is_clear_order(text: str, request: Request, cart: dict) -> bool:
    """A new request that names something to search for, and isn't a question, an edit or about an order.

    For these Genie must put a dish in the cart. It is easy to change, and nothing is ordered without a yes.
    """
    t = text.lower()
    other = (WANTS_TO_CHOOSE, EDIT, TRACK, CANCEL, USUAL, SHOW_CART)
    return request.is_concrete() and not cart["items"] and not any(p.search(t) for p in other)


def time_of_day_chips(user) -> list[str]:
    """Suggestions that suit the hour in India."""
    hour = datetime.now(timezone(timedelta(hours=5, minutes=30))).hour
    if 5 <= hour < 11:
        meal = ["Idli sambar for breakfast", "A light breakfast under 200"]
    elif 11 <= hour < 16:
        meal = ["A light lunch under 300", "Biryani for two"]
    elif 16 <= hour < 19:
        meal = ["Street food under 200", "Something sweet under 150"]
    elif 19 <= hour < 23:
        meal = ["Something spicy in 40 minutes", "North Indian dinner under 400"]
    else:
        meal = ["A quick late-night snack", "A dessert under 200"]
    return [*meal, "Kuch teekha khana hai, 300 ke andar"]
