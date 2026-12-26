"""Passwords, bearer tokens and user profiles."""
import hashlib
import hmac
import secrets
import time

from sqlalchemy import delete, select

from . import geo
from .config import TOKEN_TTL_SECONDS
from .db import Session, Token, User
from .errors import TwiggyError
from .rules import normalise_allergens, normalise_diet

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split(":")
    attempt = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT).hex()
    return hmac.compare_digest(attempt, digest)  # constant time


_DUMMY_HASH = hash_password("no such user")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(user_id: str, label: str) -> str:
    token = "twg_" + secrets.token_urlsafe(32)
    with Session.begin() as db:
        db.add(Token(token_hash=_token_hash(token), user_id=user_id, label=label,
                     expires_at=time.time() + TOKEN_TTL_SECONDS))
    return token


def revoke_token(token: str) -> None:
    with Session.begin() as db:
        db.execute(delete(Token).where(Token.token_hash == _token_hash(token)))


def user_for_token(token: str) -> User | None:
    with Session() as db:
        return db.scalar(select(User).join(Token, Token.user_id == User.id).where(
            Token.token_hash == _token_hash(token), Token.expires_at > time.time()))


def bearer(header: str | None) -> str | None:
    scheme, _, token = (header or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def profile_fields(city: str, diet: str, allergens: list[str], budget: int | None,
                   address: str = "", lat: float | None = None, lng: float | None = None) -> dict:
    """Validate a profile. Without exact coordinates the address is placed at the city centre."""
    name = geo.normalise_city(city)
    if name is None:
        raise TwiggyError("UNKNOWN_CITY", f"Twiggy delivers in {', '.join(geo.CITY_CENTRES)}", 422)
    centre = geo.CITY_CENTRES[name]
    if lat is None or lng is None:
        lat, lng = centre
    elif geo.distance_km(lat, lng, *centre) > 40:
        raise TwiggyError("OUT_OF_AREA", f"That location is outside {name}", 422)
    return {"city": name, "address": address.strip() or f"{name} city centre", "lat": lat, "lng": lng,
            "diet": normalise_diet(diet), "allergens": normalise_allergens(allergens), "budget": budget}


def create_user(profile: dict, email: str | None = None, password: str | None = None, name: str = "") -> User:
    email = email.strip().lower() if email else None
    with Session.begin() as db:
        if email and db.scalar(select(User.id).where(User.email == email)):
            raise TwiggyError("EMAIL_TAKEN", "An account with this email already exists", 409)
        user = User(id="usr_" + secrets.token_hex(8), email=email, name=name.strip(),
                    password_hash=hash_password(password) if password else None, **profile)
        db.add(user)
    return user


def login(email: str, password: str) -> User:
    with Session() as db:
        user = db.scalar(select(User).where(User.email == email.strip().lower()))
    # Hash even when the user doesn't exist, so timing doesn't reveal which emails are registered.
    if not check_password(password, user.password_hash if user and user.password_hash else _DUMMY_HASH) or not user:
        raise TwiggyError("BAD_LOGIN", "Wrong email or password", 401)
    return user


def update_profile(user_id: str, fields: dict) -> User:
    with Session.begin() as db:
        user = db.get(User, user_id)
        for key, value in fields.items():
            setattr(user, key, value)
    return user
