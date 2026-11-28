"""Accounts, shops and sessions.

- A *user* is a global identity (email + password and/or Google).
- A *membership* links a user to a shop with a role (owner | advisor | mechanic).
- A *session* is an opaque random token in an HttpOnly cookie; only its hash is stored.
- A *one-time link* (finishing a sign-up, resetting a password) is a random token
  too, stored by hash, single use and short-lived.

Whether an email address really belongs to the person using it is only ever
established by a link sent to that mailbox, or by Google vouching for the same
address. Nothing else (typing it into a form, being invited) counts, and an
unproven address is never enough to attach a Google identity to an account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, text

from shoppi.config import get_settings
from shoppi.core.actor import Actor
from shoppi.core.commands import AppError, Conflict, Forbidden, Invalid, NotFound
from shoppi.db.models import AuthSession, AuthToken, Employee, Invite, Membership, Shop, User
from shoppi.db.session import identity_tx, tenant_tx

DEFAULT_HOURS = {"0": ["08:00", "17:00"], "1": ["08:00", "17:00"], "2": ["08:00", "17:00"],
                 "3": ["08:00", "17:00"], "4": ["08:00", "17:00"], "5": None, "6": None}
SIGNUP_LINK_HOURS = 24
RESET_LINK_MINUTES = 60


class AuthError(AppError):
    status, code = 401, "unauthenticated"


class WrongPassword(Invalid):
    """The signed-in user mistyped their current password. Not a 401: the browser is
    still signed in, it is the form that is wrong."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---- Passwords and tokens ---------------------------------------------------------
#
# Stored as  scrypt$<log2 N>$<salt>$<digest>  (r=8, p=1). Hashes written before the
# cost was recorded have three fields and used N = 2**14; they still verify, and are
# upgraded the next time their owner signs in.

_LEGACY_LOG_N = 14
_R, _P = 8, 1
# Each hash needs ~128 MB at the default cost. Bounding how many run at once keeps a
# burst of sign-ins from becoming a memory problem.
_hashing = threading.BoundedSemaphore(4)
_dummy: str | None = None


def _log_n() -> int:
    return min(20, max(_LEGACY_LOG_N, get_settings().password_log_n))


def _scrypt(password: str, salt: bytes, log_n: int) -> bytes:
    n = 2 ** log_n
    with _hashing:
        return hashlib.scrypt(password.encode(), salt=salt, n=n, r=_R, p=_P, dklen=32, maxmem=max(2 ** 26, 256 * _R * n))


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise Invalid("Password must be at least 8 characters.")
    if len(password) > 1024:
        raise Invalid("Password is too long.")
    salt, log_n = os.urandom(16), _log_n()
    digest = _scrypt(password, salt, log_n)
    return f"scrypt${log_n}$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def _parse(stored: str | None) -> tuple[int, bytes, bytes] | None:
    try:
        scheme, *fields = (stored or "").split("$")
        if scheme != "scrypt" or len(fields) not in (2, 3):
            return None
        log_n = int(fields[0]) if len(fields) == 3 else _LEGACY_LOG_N
        if not _LEGACY_LOG_N <= log_n <= 20:
            return None
        return log_n, base64.b64decode(fields[-2]), base64.b64decode(fields[-1])
    except ValueError:
        return None


def verify_password(password: str, stored: str | None) -> bool:
    parsed = _parse(stored)
    if parsed is None or len(password) > 1024:
        return False
    log_n, salt, digest = parsed
    return hmac.compare_digest(_scrypt(password, salt, log_n), digest)


def needs_rehash(stored: str | None) -> bool:
    parsed = _parse(stored)
    return parsed is not None and parsed[0] < _log_n()


def _dummy_hash() -> str:
    """A hash nobody's password matches: checking against it costs what a real check costs."""
    global _dummy
    if _dummy is None or needs_rehash(_dummy):
        _dummy = hash_password(secrets.token_urlsafe(24))
    return _dummy


def warm_up() -> None:
    """Make the stand-in hash at startup, so the first sign-in attempt for an unknown
    address doesn't take longer than every later one."""
    _dummy_hash()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# Deliberately loose (o'brien@example.ie is a real address); it only has to rule out
# whitespace, a second @ and the characters that mean something in a mail header.
_EMAIL = re.compile(r"^[^@\s<>\"(),:;\\\[\]]+@[^@\s<>\"'(),:;\\\[\]]+\.[^@\s<>\"'(),:;\\\[\]]+$")


def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise Invalid("Enter a valid email address.")
    return email


# ---- Sessions ---------------------------------------------------------------------


def create_session(user_id: UUID, shop_id: UUID) -> str:
    token = new_token()
    with identity_tx(user_id) as tx:
        tx.add(AuthSession(
            token_hash=token_hash(token), user_id=user_id, shop_id=shop_id,
            expires_at=_now() + timedelta(days=get_settings().session_days),
        ))
    return token


def end_session(token: str) -> None:
    with identity_tx() as tx:
        tx.execute(delete(AuthSession).where(AuthSession.token_hash == token_hash(token)))


def end_other_sessions(user_id: UUID, keep_token: str | None) -> int:
    """Sign this user out everywhere except the session `keep_token` (all of them if None)."""
    stmt = delete(AuthSession).where(AuthSession.user_id == user_id)
    if keep_token:
        stmt = stmt.where(AuthSession.token_hash != token_hash(keep_token))
    with identity_tx() as tx:
        return tx.execute(stmt).rowcount or 0


def resolve_session(token: str | None) -> Actor:
    """Session cookie -> Actor. Raises AuthError if it is missing, expired or the
    user no longer has an active membership in that shop."""
    if not token:
        raise AuthError("Please sign in.")
    with identity_tx() as tx:
        sess = tx.get(AuthSession, token_hash(token))
        if sess is None or sess.expires_at < _now():
            raise AuthError("Your session has expired. Please sign in again.")
        user = tx.get(User, sess.user_id)
        user_id, shop_id, name = sess.user_id, sess.shop_id, user.name if user else ""
    with identity_tx(user_id) as tx:
        member = tx.scalar(select(Membership).where(Membership.user_id == user_id, Membership.shop_id == shop_id))
    if member is None or member.status != "active":
        raise AuthError("You no longer have access to this shop.")
    return Actor(shop_id=shop_id, user_id=user_id, role=member.role, name=name, employee_id=member.employee_id)


def memberships_for(user_id: UUID) -> list[dict]:
    with identity_tx(user_id) as tx:
        rows = tx.execute(
            select(Membership.shop_id, Membership.role).where(Membership.user_id == user_id, Membership.status == "active")
        ).all()
    out = []
    for shop_id, role in rows:
        with tenant_tx(Actor(shop_id=shop_id, user_id=user_id, role=role)) as tx:
            shop = tx.get(Shop, shop_id)
            out.append({"shop_id": str(shop_id), "shop_name": shop.name if shop else "", "role": role})
    return out


def account(user_id: UUID, current_token: str | None) -> dict:
    """What the signed-in person needs to manage their own sign-in."""
    with identity_tx() as tx:
        user = tx.get(User, user_id)
        if user is None:
            raise AuthError("Please sign in.")
        others = select(func.count()).select_from(AuthSession).where(AuthSession.user_id == user_id, AuthSession.expires_at > _now())
        if current_token:
            others = others.where(AuthSession.token_hash != token_hash(current_token))
        return {"email": user.email, "name": user.name, "has_password": bool(user.password_hash),
                "google_linked": user.google_sub is not None, "email_verified": user.email_verified_at is not None,
                "other_sessions": tx.scalar(others) or 0}


def purge_expired() -> int:
    """Delete sessions and one-time links that can no longer be used."""
    with identity_tx() as tx:
        sessions = tx.execute(delete(AuthSession).where(AuthSession.expires_at < _now())).rowcount or 0
        tokens = tx.execute(delete(AuthToken).where(AuthToken.expires_at < _now())).rowcount or 0
    return sessions + tokens


# ---- Sign up ----------------------------------------------------------------------


def any_users() -> bool:
    with identity_tx() as tx:
        return tx.scalar(select(User.id).limit(1)) is not None


def _signup_fields(shop_name: str, name: str, email: str, timezone_name: str) -> tuple[str, str, str]:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    email = clean_email(email)
    if not shop_name.strip() or not name.strip():
        raise Invalid("Shop name and your name are required.")
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise Invalid(f"'{timezone_name}' is not a valid timezone.") from e
    return email, name.strip(), shop_name.strip()


SIGNUP_CLOSED = "Sign-up is closed on this server. Ask your shop's owner for an invite."


def _only_first_account(tx) -> None:
    """Hold the sign-up lock for this transaction and refuse unless no account exists
    yet. Used when sign-up is closed: it makes "the first account can always be
    created" true for exactly one account, however many people try at once."""
    tx.execute(text("SELECT pg_advisory_xact_lock(hashtext('shoppi.first-account'))"))
    if tx.scalar(select(User.id).limit(1)) is not None:
        raise Forbidden(SIGNUP_CLOSED)


def signup(*, shop_name: str, name: str, email: str, password: str, timezone_name: str = "America/New_York",
           first_account_only: bool = False) -> tuple[str, UUID]:
    """Create a user, a shop and the owner membership straight away. Returns
    (session token, shop id). The address is taken on trust, so this is for servers
    with no outgoing email, and for scripts; with email, see begin_signup()."""
    email, name, shop_name = _signup_fields(shop_name, name, email, timezone_name)
    password_hash = hash_password(password)
    with identity_tx() as tx:
        if first_account_only:
            _only_first_account(tx)
        if tx.scalar(select(User.id).where(User.email == email)):
            raise Conflict("An account with that email already exists. Sign in instead.")
        user = User(email=email, name=name, password_hash=password_hash)
        tx.add(user)
        tx.flush()
        user_id = user.id

    shop_id = create_shop(user_id, name, shop_name, timezone_name)
    return create_session(user_id, shop_id), shop_id


def begin_signup(*, shop_name: str, name: str, email: str, password: str, timezone_name: str = "America/New_York",
                 starter: bool = True, issue: bool = True) -> tuple[str, str | None, bool]:
    """First half of a sign-up on a server that can send email: remember what was
    asked for. Returns (email, link token, already registered?); the caller emails
    the link to that address.

    Nothing is created until the link is used (complete_signup), so an address
    can't be claimed, or squatted on, by someone who doesn't receive its mail.
    There is no token if the address already has an account, or if `issue` is
    False (the caller isn't going to send anything, so there would be no way to
    use it). The work done, and what the caller answers, is the same in every case,
    so the form doesn't reveal who has an account.

    Earlier links for the same address are left alone: each one only works with
    the password chosen in *its* request, so a second request (possibly someone
    else's) must not cancel the first."""
    email, name, shop_name = _signup_fields(shop_name, name, email, timezone_name)
    password_hash = hash_password(password)  # before the lookup: every outcome costs the same
    token = new_token()
    with identity_tx() as tx:
        if tx.scalar(select(User.id).where(User.email == email)):
            return email, None, True
        if not issue:
            return email, None, False
        tx.add(AuthToken(token_hash=token_hash(token), purpose="signup", email=email,
                         payload={"shop_name": shop_name, "name": name, "timezone": timezone_name, "starter": bool(starter),
                                  "password_hash": password_hash},
                         expires_at=_now() + timedelta(hours=SIGNUP_LINK_HOURS)))
    return email, token, False


def signup_link_email(token: str) -> str | None:
    """The address a sign-up link was sent to, if the link is still good (for attempt limits)."""
    with identity_tx() as tx:
        row = tx.get(AuthToken, token_hash(token or ""))
        return row.email if row is not None and row.purpose == "signup" and row.expires_at >= _now() else None


def complete_signup(token: str, password: str, *, first_account_only: bool = False) -> tuple[str, UUID, bool]:
    """Second half: the emailed link was opened *and* the password chosen at sign-up
    was entered again. Creates the account and the shop. Returns (session token,
    shop id, install starter data?).

    The link shows the person reads that mailbox; the password shows they are the
    one who filled in the form. Without the second check, anyone could sign up with
    a stranger's address and a password of their own, and wait for the stranger (or
    a mail scanner) to open the link."""
    with identity_tx() as tx:
        row = tx.get(AuthToken, token_hash(token or ""), with_for_update=True)
        if row is None or row.purpose != "signup" or row.expires_at < _now():
            raise NotFound("This link is invalid or has expired. Please sign up again.")
        email, p = row.email, dict(row.payload or {})
    if not verify_password(password, p.get("password_hash")):
        raise AuthError("That isn't the password you chose when you signed up.")
    with identity_tx() as tx:
        if first_account_only:
            _only_first_account(tx)
        # Taken again, under lock: two people opening the same link create one account.
        row = tx.get(AuthToken, token_hash(token), with_for_update=True)
        if row is None:
            raise NotFound("This link has already been used. Sign in instead.")
        tx.execute(delete(AuthToken).where(AuthToken.email == email, AuthToken.purpose == "signup"))
        if tx.scalar(select(User.id).where(User.email == email)):
            raise Conflict("An account with that email already exists. Sign in instead.")
        user = User(email=email, name=p["name"], password_hash=p["password_hash"], email_verified_at=_now())
        tx.add(user)
        tx.flush()
        user_id = user.id
    shop_id = create_shop(user_id, p["name"], p["shop_name"], p["timezone"])
    return create_session(user_id, shop_id), shop_id, bool(p.get("starter"))


def create_shop(user_id: UUID, user_name: str, shop_name: str, timezone_name: str) -> UUID:
    shop_id = uuid4()
    actor = Actor(shop_id=shop_id, user_id=user_id, role="owner", kind="system", source="signup", name=user_name)
    with tenant_tx(actor, command="shops.create", vertical="admin") as tx:
        tx.add(Shop(id=shop_id, name=shop_name, timezone=timezone_name, hours=DEFAULT_HOURS,
                    settings={}, hook_id=secrets.token_urlsafe(24)))
        tx.flush()
        employee = Employee(name=user_name, kind="owner", skill_level=3)
        tx.add(employee)
        tx.flush()
        tx.add(Membership(user_id=user_id, role="owner", employee_id=employee.id))
    return shop_id


# ---- Sign in ----------------------------------------------------------------------


def check_password(email: str, password: str) -> User | None:
    """The user if the password is right, else None. An unknown address costs the
    same work as a wrong password, so timing doesn't reveal who has an account."""
    with identity_tx() as tx:
        user = tx.scalar(select(User).where(User.email == (email or "").strip().lower()))
    stored = user.password_hash if user else None
    matches = verify_password(password, stored or _dummy_hash())
    if stored and not matches and needs_rehash(stored):
        # A hash from before the cost was raised answers faster than the stand-in used
        # for unknown addresses, which would give its account away: make up the difference.
        verify_password(password, _dummy_hash())
    if user is None or not stored or not matches:
        return None
    if needs_rehash(stored):
        upgraded = hash_password(password)
        with identity_tx() as tx:
            row = tx.get(User, user.id)
            if row is not None and row.password_hash == stored:
                row.password_hash = upgraded
    return user


def login(email: str, password: str, shop_id: UUID | None = None) -> tuple[str, UUID]:
    user = check_password(email, password)
    # Same error for unknown email and wrong password, so accounts can't be enumerated.
    if user is None:
        raise AuthError("Wrong email or password.")
    return start_session_for(user.id, shop_id)


def start_session_for(user_id: UUID, shop_id: UUID | None = None) -> tuple[str, UUID]:
    shops = memberships_for(user_id)
    if not shops:
        raise Forbidden("Your account isn't a member of any shop. Ask the shop owner for an invite.")
    chosen = next((s for s in shops if shop_id and s["shop_id"] == str(shop_id)), shops[0])
    return create_session(user_id, UUID(chosen["shop_id"])), UUID(chosen["shop_id"])


# ---- Passwords: change and reset --------------------------------------------------


def change_password(user_id: UUID, current: str, new: str, keep_token: str | None) -> int:
    """Set a new password and sign the user out everywhere else. Returns how many
    other sessions were ended."""
    with identity_tx() as tx:
        user = tx.get(User, user_id)
        stored = user.password_hash if user else None
    if user is None:
        raise AuthError("Please sign in.")
    if stored and not verify_password(current, stored):
        raise WrongPassword("Your current password is wrong.")
    new_hash = hash_password(new)
    with identity_tx() as tx:
        tx.get(User, user_id).password_hash = new_hash
        tx.execute(delete(AuthToken).where(AuthToken.user_id == user_id, AuthToken.purpose == "reset"))
    return end_other_sessions(user_id, keep_token)


def begin_password_reset(email: str, *, emailed: bool) -> tuple[str, str] | None:
    """Make a one-time reset link for this account: returns (email, token), or None
    if there is no such account (callers must not let on which).

    `emailed` says how the link will reach the person. Only a link sent to the
    mailbox shows, when it is used, that the address is really theirs."""
    email = (email or "").strip().lower()
    token = new_token()
    with identity_tx() as tx:
        user = tx.scalar(select(User).where(User.email == email))
        if user is None:
            return None
        tx.execute(delete(AuthToken).where(AuthToken.user_id == user.id, AuthToken.purpose == "reset"))
        tx.add(AuthToken(token_hash=token_hash(token), purpose="reset", user_id=user.id, email=user.email,
                         payload={"emailed": bool(emailed)}, expires_at=_now() + timedelta(minutes=RESET_LINK_MINUTES)))
        return user.email, token


def reset_password(token: str, new: str) -> str:
    """Use a reset link: set the password and end every session the account has.
    Returns the account's email address."""
    new_hash = hash_password(new)
    with identity_tx() as tx:
        row = tx.get(AuthToken, token_hash(token or ""), with_for_update=True)
        if row is None or row.purpose != "reset" or row.user_id is None or row.expires_at < _now():
            raise NotFound("This reset link is invalid or has expired. Ask for a new one.")
        user = tx.get(User, row.user_id)
        user.password_hash = new_hash
        if (row.payload or {}).get("emailed") and user.email_verified_at is None:
            user.email_verified_at = _now()
        tx.execute(delete(AuthToken).where(AuthToken.user_id == user.id, AuthToken.purpose == "reset"))
        tx.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
        return user.email


# ---- Google -----------------------------------------------------------------------


def google_user(sub: str, email: str) -> UUID:
    """The account a Google identity signs in to. `email` must be one Google reports as verified.

    An account is found by the Google id it was linked to. Failing that, the same
    address is only enough when the account's owner has already shown the mailbox
    is theirs. Otherwise someone could register another person's address with a
    password of their own and wait for that person to "sign in with Google" into
    an account the registrant can still open."""
    with identity_tx() as tx:
        user = tx.scalar(select(User).where(User.google_sub == sub))
        if user is not None:
            return user.id
        user = tx.scalar(select(User).where(User.email == email.lower()))
        if user is None:
            raise Forbidden("No Shoppi account uses that Google address. Ask your shop for an invite.")
        if user.google_sub is not None:
            raise Forbidden("This Shoppi account is linked to a different Google account. Sign in with your password.")
        if user.email_verified_at is None:
            raise Forbidden("That address has a Shoppi account that isn't linked to Google yet. "
                            "Sign in with your password, then use Connect Google under Settings, Account.")
        user.google_sub = sub
        return user.id


def link_google(user_id: UUID, sub: str, email: str) -> None:
    """Attach a Google identity to the signed-in user's own account."""
    with identity_tx() as tx:
        user = tx.get(User, user_id)
        if user is None:
            raise AuthError("Please sign in.")
        if email.lower() != user.email:
            raise Invalid(f"That Google account uses a different address from this Shoppi account ({user.email}).")
        if tx.scalar(select(User.id).where(User.google_sub == sub, User.id != user_id)):
            raise Conflict("That Google account is already linked to another Shoppi account.")
        user.google_sub = sub
        if user.email_verified_at is None:  # Google vouches for the same address
            user.email_verified_at = _now()


# ---- Invites ----------------------------------------------------------------------


def lookup_invite(token: str) -> dict:
    with identity_tx() as tx:
        row = tx.execute(text("SELECT shop_id, invite_id FROM resolve_invite(:h)"), {"h": token_hash(token)}).first()
    if row is None:
        raise NotFound("This invite link is invalid or has expired.")
    with tenant_tx(Actor.system(row.shop_id, "invite")) as tx:
        invite, shop = tx.get(Invite, row.invite_id), tx.get(Shop, row.shop_id)
        return {"shop_id": row.shop_id, "invite_id": row.invite_id, "email": invite.email, "role": invite.role,
                "shop_name": shop.name, "employee_id": invite.employee_id}


def accept_invite(token: str, name: str, password: str) -> tuple[str, UUID]:
    info = lookup_invite(token)
    email = clean_email(info["email"])
    with identity_tx() as tx:
        exists = tx.scalar(select(User.id).where(User.email == email)) is not None
    if exists:
        user = check_password(email, password)
        if user is None:
            raise AuthError("You already have an account with this email. Enter its password to join the shop.")
        user_id, user_name = user.id, user.name
    else:
        if not name.strip():
            raise Invalid("Your name is required.")
        password_hash = hash_password(password)
        with identity_tx() as tx:
            user = User(email=email, name=name.strip(), password_hash=password_hash)
            tx.add(user)
            tx.flush()
            user_id, user_name = user.id, user.name

    actor = Actor(shop_id=info["shop_id"], user_id=user_id, role=info["role"], kind="system", source="invite", name=user_name)
    with tenant_tx(actor, command="invites.accept", vertical="admin") as tx:
        # An invite is for someone who isn't a member. One left over from before they
        # joined must not change their role, or switch a disabled login back on.
        existing = tx.scalar(select(Membership).where(Membership.user_id == user_id, Membership.shop_id == info["shop_id"]))
        if existing is not None:
            raise Conflict("You're already a member of this shop. Sign in instead." if existing.status == "active"
                           else "Your access to this shop has been turned off. Ask its owner to restore it.")
        invite = tx.get(Invite, info["invite_id"])
        invite.accepted_at = _now()
        employee_id = invite.employee_id
        if employee_id is None:
            kind = "tech" if invite.role == "mechanic" else "advisor"
            employee = Employee(name=user_name, kind=kind, email=email)
            tx.add(employee)
            tx.flush()
            employee_id = employee.id
        tx.add(Membership(user_id=user_id, role=invite.role, employee_id=employee_id))
        # Any other invite still open for this address is now spent too.
        tx.execute(delete(Invite).where(Invite.email == email, Invite.accepted_at.is_(None), Invite.id != invite.id))
    return create_session(user_id, info["shop_id"]), info["shop_id"]
