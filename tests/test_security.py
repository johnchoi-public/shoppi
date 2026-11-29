"""Security behaviour, one section per concern: request limits, repeating events,
the account lifecycle, sign-in throttling, closed sign-up, scheduling overrides, who
sees the history, what deletion really deletes, owners, and response headers."""

import base64
import hashlib
import json
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from shoppi import mail
from shoppi.auth import service as auth
from shoppi.config import get_settings
from shoppi.core.commands import Forbidden, Invalid, decide_change_request, execute, run_query
from shoppi.core.permissions import ENTITY_AREA
from shoppi.db import rls
from shoppi.db.base import Base
from shoppi.db.session import identity_tx, tenant_tx
from shoppi.knowledge.embeddings import set_embeddings
from shoppi.web.app import create_app
from shoppi.web.security import MAX_SMALL_BYTES, MAX_UPLOAD_BYTES, RateLimiter, TooMany
from tests.conftest import OWNER_URL, next_weekday
from tests.fakes import ScriptedChatModel, WordHashEmbeddings

H = {"X-Requested-With": "shoppi"}
PW = "correct-horse-battery"
MON = next_weekday(0)


@pytest.fixture(autouse=True)
def offline_embeddings():
    set_embeddings(WordHashEmbeddings())
    yield
    set_embeddings(None)


class Outbox:
    """Stands in for SMTP: keeps what would have been sent."""

    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def send(self, to, subject, body):
        self.sent.append((to, subject, body))

    def token(self, i: int = -1) -> str:
        return re.search(r"#([\w-]+)", self.sent[i][2]).group(1)


@pytest.fixture
def outbox():
    box = Outbox()
    mail.set_mailer(box)
    yield box
    mail.set_mailer(None)


def iso(dt):
    return dt.replace(tzinfo=None).isoformat(timespec="seconds")


def client(agent=None) -> TestClient:
    return TestClient(create_app(agent=agent), headers=H)


def new_account(shop_name: str = "Sec Shop") -> str:
    """An owner with a shop, created without going through the sign-up form."""
    email = f"owner-{uuid4().hex[:8]}@example.com"
    auth.signup(shop_name=shop_name, name="Olive Owner", email=email, password=PW)
    return email


def logged_in(email: str, password: str = PW, agent=None) -> TestClient:
    c = client(agent)
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


def q(c, name, args=None):
    r = c.post(f"/api/q/{name}", json=args or {})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def cmd(c, name, args=None):
    r = c.post(f"/api/cmd/{name}", json=args or {})
    assert r.status_code == 200, r.text
    return r.json()


def invited(owner: TestClient, role: str = "mechanic") -> TestClient:
    link = cmd(owner, "members.invite", {"email": f"{role}-{uuid4().hex[:6]}@example.com", "role": role})["result"]["link"]
    member = client()
    assert member.post(f"/api/auth/invite/{link.rsplit('/', 1)[1]}", json={"name": "Max Member", "password": "wrench-and-socket"}).status_code == 200
    return member


def history_text(shop) -> str:
    """Everything the change history holds for a shop, as one string to search."""
    with tenant_tx(shop.owner) as tx:
        return json.dumps([[r.before, r.after] for r in tx.execute(text("SELECT before, after FROM audit_log"))], default=str)


# ---- Request limits (bodies are capped and uploads authenticated before being read) ----


def test_request_bodies_are_capped_before_they_are_read():
    c = client()
    big = b'{"email": "a@example.com", "password": "' + b"x" * (MAX_SMALL_BYTES + 10) + b'"}'
    r = c.post("/api/auth/login", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"

    def chunks():  # no Content-Length: the bytes are counted as they arrive
        for _ in range(40):
            yield b"x" * 4096

    r = c.post("/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"
    assert c.post("/api/auth/login", content=b"{}", headers={"Content-Type": "application/json", "Content-Length": "abc"}).status_code in (400, 422)
    # An ordinary request is unaffected.
    assert c.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong-password"}).status_code == 401


def test_uploads_need_a_session_before_any_of_the_file_is_read():
    anonymous = client()
    assert anonymous.post("/api/documents/upload", files={"file": ("a.md", b"# hello", "text/markdown")}).status_code == 401
    # A body that isn't even a valid upload gets the same answer, because nobody tried to parse it.
    r = anonymous.post("/api/documents/upload", content=b"not a multipart body", headers={"Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"

    owner = logged_in(new_account())
    too_big = owner.post("/api/documents/upload", files={"file": ("big.txt", b"x" * (MAX_UPLOAD_BYTES + 2 * 1024 * 1024), "text/plain")})
    assert too_big.status_code == 413
    assert owner.post("/api/documents/upload", files={"file": ("ok.md", b"# Fine\nSmall files still work.", "text/markdown")}).status_code == 200


def make_pdf(words: str) -> bytes:
    """A one-page PDF containing `words` as real text."""
    import io

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 100 Td ({words}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_pdfs_are_read_in_a_separate_limited_process(monkeypatch):
    from shoppi.knowledge import ingest

    owner = logged_in(new_account())
    r = owner.post("/api/documents/upload", files={"file": ("policy.pdf", make_pdf("Brake pads are covered for 24 months"), "application/pdf")})
    assert r.status_code == 200 and r.json()["result"]["status"] == "indexed", r.text
    assert q(owner, "documents.search", {"query": "brake pads covered"})[0]["source"] == "policy"

    broken = owner.post("/api/documents/upload", files={"file": ("broken.pdf", b"%PDF-1.7 this is not a pdf", "application/pdf")})
    assert broken.status_code == 422 and "PDF" in broken.json()["error"]["message"]

    # A file that takes too long is abandoned (the child is killed), not waited for.
    monkeypatch.setattr(ingest, "PDF_TIMEOUT_S", 0.001)
    with pytest.raises(ingest.UnsupportedDocument, match="too long"):
        ingest.extract_text("slow.pdf", make_pdf("anything"))
    monkeypatch.setattr(ingest, "PDF_TIMEOUT_S", 30)
    monkeypatch.setattr(ingest, "PDF_MAX_PAGES", 0)
    with pytest.raises(ingest.UnsupportedDocument, match="pages"):
        ingest.extract_text("long.pdf", make_pdf("anything"))


def test_someone_without_access_is_refused_before_their_upload_is_parsed(monkeypatch):
    from shoppi.integrations import transcripts

    owner = logged_in(new_account())
    mechanic = invited(owner)  # mechanics can't see phone calls

    def never(*_a, **_k):
        raise AssertionError("the upload was parsed for someone with no access")

    monkeypatch.setattr(transcripts, "parse_plain_text", never)
    r = mechanic.post("/api/calls/upload", data={"text": "Shop: Hello.\nCustomer: My truck won't start."})
    assert r.status_code == 403


# ---- Repeating events (working out the dates always finishes) ---------------------------


def finishes(fn, *args, within: float = 30):
    """Call fn(*args) on another thread and hand back what it returns or raises. A call
    that never comes back fails the test; made directly, it would hang the whole run."""
    outcome = {}

    def call():
        try:
            outcome["value"] = fn(*args)
        except BaseException as e:
            outcome["error"] = e

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(within)
    assert not worker.is_alive(), f"{getattr(fn, '__name__', fn)} was still running after {within}s"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def test_the_dates_of_a_repeating_event_stop_at_repeat_until():
    from shoppi.domain.schedule import MAX_REPEATS, _repeat_dates

    thirty_first = [1, 3, 5, 7, 8, 10, 12]  # a monthly repeat on the 31st skips the months without one
    assert [d.month for d in finishes(_repeat_dates, date(2027, 1, 31), "monthly", date(2027, 12, 31))] == thirty_first
    # The same in the last year a date can hold. The months after it can't be made into
    # dates either, which used to count as "skip this month": the loop never ended.
    assert [d.month for d in finishes(_repeat_dates, date(9999, 1, 31), "monthly", date(9999, 12, 31))] == thirty_first
    assert finishes(_repeat_dates, date(9999, 12, 30), "daily", date(9999, 12, 31)) == [date(9999, 12, 30), date(9999, 12, 31)]
    assert finishes(_repeat_dates, date(9999, 12, 20), "weekly", date(9999, 12, 31)) == [date(9999, 12, 20), date(9999, 12, 27)]
    # However far away repeat_until is, a series has a most it can be.
    for repeat in ("daily", "weekly", "monthly"):
        assert len(finishes(_repeat_dates, date(2027, 1, 31), repeat, date(9999, 12, 31))) == MAX_REPEATS
    # Ending before it starts leaves nothing to create.
    assert finishes(_repeat_dates, date(2027, 6, 15), "monthly", date(2027, 6, 14)) == []


def test_no_member_can_tie_up_the_server_with_a_repeating_event(shop):
    """It takes no edit rights to reach the command: proposing a change runs it in full, as a dry run."""
    event = {"title": "x", "start": "9999-01-31T10:00:00", "end": "9999-01-31T11:00:00", "repeat": "monthly", "repeat_until": "9999-12-31"}
    proposal = finishes(execute, shop.member("mechanic"), "events.create", event)
    assert proposal["status"] == "pending"
    assert len(proposal["change_request"]["preview"]) + proposal["change_request"]["preview_hidden"] == 7
    assert finishes(execute, shop.owner, "events.create", event)["result"]["created"] == 7
    with pytest.raises(Invalid, match="on or after"):
        execute(shop.owner, "events.create", {**event, "repeat_until": "9998-12-31"})


# ---- Account lifecycle ---------------------------------------------------------------


def test_with_email_an_account_exists_only_after_its_link_is_opened(outbox):
    c = client()
    email = f"owner-{uuid4().hex[:8]}@example.com"
    form = {"shop_name": "Mail Shop <b>", "name": "Olive Owner", "email": email, "password": PW, "starter": False}
    r = c.post("/api/auth/signup", json=form)
    assert r.json() == {"ok": True, "pending": True} and "set-cookie" not in r.headers
    assert c.get("/api/auth/me").status_code == 401
    assert c.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 401
    with identity_tx() as tx:
        assert tx.execute(text("SELECT count(*) FROM users WHERE email = :e"), {"e": email}).scalar() == 0
    to, _subject, body = outbox.sent[-1]
    # Sent to the address, with the token in the fragment, and nothing the stranger typed.
    assert to == email and "/verify#" in body and "Mail Shop" not in body and "Olive" not in body
    link = outbox.token()

    # Someone else asks to sign up with the same address and a password of their own.
    client().post("/api/auth/signup", json={**form, "shop_name": "Not Yours", "password": "mallorys-password"})
    theirs = outbox.token()
    assert theirs != link
    # Opening that link is not enough: it only works with the password chosen in *that* request,
    # which the person reading the mailbox doesn't know. And it didn't cancel the real link.
    assert c.post("/api/auth/verify", json={"token": theirs, "password": PW}).status_code == 401
    assert c.post("/api/auth/verify", json={"token": link, "password": "mallorys-password"}).status_code == 401
    with identity_tx() as tx:
        assert tx.execute(text("SELECT count(*) FROM users WHERE email = :e"), {"e": email}).scalar() == 0

    assert c.post("/api/auth/verify", json={"token": "not-the-token", "password": PW}).status_code == 404
    done = c.post("/api/auth/verify", json={"token": link, "password": PW})
    assert done.status_code == 200 and c.get("/api/auth/me").json()["shop"]["name"] == "Mail Shop <b>"
    assert c.get("/api/auth/account").json()["email_verified"] is True
    assert client().post("/api/auth/verify", json={"token": link, "password": PW}).status_code == 404  # single use
    # The other request's link died with it: the address is taken now.
    assert client().post("/api/auth/verify", json={"token": theirs, "password": "mallorys-password"}).status_code == 404

    # Signing up again with that address: the same answer, and a notice instead of a link.
    again = client().post("/api/auth/signup", json={**form, "password": "someone-elses-password"})
    assert again.json() == {"ok": True, "pending": True}
    assert outbox.sent[-1][0] == email and "already has an account" in outbox.sent[-1][2] and "#" not in outbox.sent[-1][2]
    assert client().post("/api/auth/login", json={"email": email, "password": "someone-elses-password"}).status_code == 401


def test_password_reset_by_email_ends_every_session(outbox):
    email = new_account()
    phone, laptop = logged_in(email), logged_in(email)
    anyone = client()
    assert anyone.post("/api/auth/password/forgot", json={"email": email}).json() == {"ok": True}
    assert anyone.post("/api/auth/password/forgot", json={"email": "nobody@example.com"}).json() == {"ok": True}
    assert [m[0] for m in outbox.sent] == [email]  # nothing is sent for an address with no account
    token = outbox.token()
    assert "/reset#" in outbox.sent[-1][2]

    assert anyone.post("/api/auth/password/reset", json={"token": token, "password": "short"}).status_code == 422
    assert anyone.post("/api/auth/password/reset", json={"token": token, "password": "a-brand-new-password"}).status_code == 200
    assert anyone.post("/api/auth/password/reset", json={"token": token, "password": "another-password"}).status_code == 404
    assert phone.get("/api/auth/me").status_code == 401 and laptop.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/login", json={"email": email, "password": PW}).status_code == 401
    assert logged_in(email, "a-brand-new-password").get("/api/auth/account").json()["email_verified"] is True

    # Only a few emails an hour go to any one address, whoever asks.
    for _ in range(5):
        anyone.post("/api/auth/password/forgot", json={"email": email})
    assert len(outbox.sent) <= 3


def test_without_email_resets_go_through_whoever_runs_the_server():
    email = new_account()
    assert client().post("/api/auth/password/forgot", json={"email": email}).status_code == 422
    assert client().get("/api/auth/config").json()["email"] is False
    # scripts/reset_password.py makes the same kind of one-time link.
    _, token = auth.begin_password_reset(email, emailed=False)
    assert client().post("/api/auth/password/reset", json={"token": token, "password": "a-brand-new-password"}).status_code == 200
    account = logged_in(email, "a-brand-new-password").get("/api/auth/account").json()
    assert account["email_verified"] is False  # a link handed over in person proves nothing about the mailbox
    assert auth.begin_password_reset("nobody@example.com", emailed=False) is None


def test_changing_the_password_signs_out_other_devices():
    email = new_account()
    here, there = logged_in(email), logged_in(email)
    account = here.get("/api/auth/account").json()
    assert account["email"] == email and account["has_password"] is True and account["google_linked"] is False
    assert account["other_sessions"] == 2  # `there`, and the session sign-up started
    wrong = here.post("/api/auth/password", json={"current_password": "not-my-password", "new_password": "a-brand-new-password"})
    assert wrong.status_code == 422 and here.get("/api/auth/me").status_code == 200  # still signed in: only the form was wrong
    assert here.post("/api/auth/password", json={"current_password": PW, "new_password": "short"}).status_code == 422
    done = here.post("/api/auth/password", json={"current_password": PW, "new_password": "a-brand-new-password"})
    assert done.status_code == 200 and done.json()["sessions_ended"] == 2
    assert here.get("/api/auth/me").status_code == 200 and there.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/login", json={"email": email, "password": PW}).status_code == 401

    third = logged_in(email, "a-brand-new-password")
    assert here.post("/api/auth/sessions/revoke_others").json()["sessions_ended"] == 1
    assert third.get("/api/auth/me").status_code == 401 and here.get("/api/auth/me").status_code == 200
    assert client().post("/api/auth/password", json={"current_password": PW, "new_password": "x" * 12}).status_code == 401


def test_google_sign_in_never_adopts_an_address_nobody_confirmed(outbox):
    # Someone registers a stranger's address with a password of their own...
    victim = f"victim-{uuid4().hex[:8]}@example.com"
    auth.signup(shop_name="Squat", name="Mallory", email=victim, password="mallorys-password")
    with identity_tx() as tx:
        squatter = tx.execute(text("SELECT id FROM users WHERE email = :e"), {"e": victim}).scalar()
    # ...and the stranger later signs in with Google. They are not let into that account.
    with pytest.raises(Forbidden, match="isn't linked"):
        auth.google_user("google-victim", victim)
    with identity_tx() as tx:
        assert tx.execute(text("SELECT google_sub FROM users WHERE id = :i"), {"i": squatter}).scalar() is None
    with pytest.raises(Forbidden, match="No Shoppi account"):
        auth.google_user("google-nobody", "nobody@example.com")

    # Linking is done from inside the account, and only to a Google identity with the same address.
    with pytest.raises(Invalid, match="different address"):
        auth.link_google(squatter, "google-other", "someone-else@example.com")
    auth.link_google(squatter, "google-victim", victim)
    assert auth.google_user("google-victim", victim) == squatter

    # An address confirmed by an emailed link is enough by itself.
    email = f"owner-{uuid4().hex[:8]}@example.com"
    _, token, _ = auth.begin_signup(shop_name="Confirmed", name="Olive Owner", email=email, password=PW)
    auth.complete_signup(token, PW)
    user_id = auth.google_user("google-olive", email)
    assert auth.google_user("google-olive", "renamed@example.com") == user_id  # found by Google id from then on
    with pytest.raises(Forbidden, match="different Google account"):
        auth.google_user("google-impostor", email)
    with pytest.raises(Exception):  # one Google identity, one account
        auth.link_google(squatter, "google-olive", victim)


def test_expired_sessions_and_links_are_purged():
    email = new_account()
    c = logged_in(email)
    _, token = auth.begin_password_reset(email, emailed=False)
    with identity_tx() as tx:
        past = datetime.now(timezone.utc) - timedelta(minutes=1)
        tx.execute(text("UPDATE auth_sessions SET expires_at = :t WHERE user_id = (SELECT id FROM users WHERE email = :e)"), {"t": past, "e": email})
        tx.execute(text("UPDATE auth_tokens SET expires_at = :t WHERE email = :e"), {"t": past, "e": email})
    assert c.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/password/reset", json={"token": token, "password": "a-brand-new-password"}).status_code == 404
    assert auth.purge_expired() >= 2
    with identity_tx() as tx:
        assert tx.execute(text("SELECT count(*) FROM auth_tokens WHERE email = :e"), {"e": email}).scalar() == 0


# ---- Sign-in throttling ---------------------------------------------------------------


def from_address(app, address: str) -> TestClient:
    """A client of `app` that appears to come from this address (same app, so the same attempt counters)."""
    return TestClient(app, headers=H, client=(address, 50000))


def test_one_client_guessing_is_stopped_without_locking_the_owner_out():
    email, other = new_account(), new_account()
    app = create_app()
    guesser, owner = from_address(app, "203.0.113.7"), from_address(app, "198.51.100.20")
    for _ in range(10):
        assert guesser.post("/api/auth/login", json={"email": email, "password": "wrong-password"}).status_code == 401
    locked = guesser.post("/api/auth/login", json={"email": email.upper(), "password": PW})
    assert locked.status_code == 429 and locked.json()["error"]["code"] == "rate_limited"  # that client: even the right password, for now
    assert guesser.post("/api/auth/login", json={"email": other, "password": PW}).status_code == 200  # other accounts are unaffected
    # The account's owner, somewhere else, still gets in: one client can't lock everyone out.
    assert owner.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200


def test_many_clients_sharing_the_guessing_hit_the_account_wide_limit():
    email, other = new_account(), new_account()
    app = create_app()
    for i in range(10):  # ten clients, ten wrong guesses each
        c = from_address(app, f"203.0.113.{i + 1}")
        assert [c.post("/api/auth/login", json={"email": email, "password": "wrong-password"}).status_code for _ in range(10)] == [401] * 10
    fresh = from_address(app, "198.51.100.20")
    assert fresh.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 429
    assert fresh.post("/api/auth/login", json={"email": other, "password": PW}).status_code == 200
    # A password reset clears it: the guesses were at the old password.
    _, token = auth.begin_password_reset(email, emailed=False)
    assert fresh.post("/api/auth/password/reset", json={"token": token, "password": "a-brand-new-password"}).status_code == 200
    assert fresh.post("/api/auth/login", json={"email": email, "password": "a-brand-new-password"}).status_code == 200


def test_a_burst_of_parallel_guesses_cannot_slip_under_the_limit():
    from concurrent.futures import ThreadPoolExecutor

    email = new_account()
    app = create_app()

    def guess(_):
        return from_address(app, "203.0.113.99").post("/api/auth/login", json={"email": email, "password": "wrong-password"}).status_code

    with ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(guess, range(30)))
    assert sorted(codes) == [401] * 10 + [429] * 20  # counted before the check, so exactly ten were tried


def test_ipv6_clients_are_counted_by_their_network_not_by_single_addresses():
    from shoppi.web.security import client_key

    assert client_key("2001:db8:1:2::1") == client_key("2001:db8:1:2:ffff:ffff:ffff:ffff") == "2001:db8:1:2::/64"
    assert client_key("2001:db8:1:3::1") != client_key("2001:db8:1:2::1")
    assert client_key("203.0.113.9") == "203.0.113.9" and client_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert client_key(None) == client_key("not an address") == "unknown"


def test_one_client_cannot_try_a_password_across_many_accounts():
    c = client()
    codes = [c.post("/api/auth/login", json={"email": f"user{i}@example.com", "password": "Winter2026!"}).status_code for i in range(31)]
    assert codes[:30] == [401] * 30 and codes[30] == 429


def test_rate_limiter_memory_is_bounded():
    limiter = RateLimiter(max_keys=100)
    for i in range(2000):  # e.g. a different made-up address on every request
        limiter.check(f"key-{i}", 5, 60)
    assert len(limiter) <= 100
    for _ in range(5):
        limiter.check("one-key", 5, 60)
    with pytest.raises(TooMany):
        limiter.check("one-key", 5, 60)
    assert limiter.blocked("one-key", 5, 60)
    limiter.reset("one-key")
    assert not limiter.blocked("one-key", 5, 60)


def test_unknown_and_known_accounts_cost_the_same_work(monkeypatch):
    email = new_account()
    auth._dummy_hash()  # made once, on first use
    costs = []
    real = auth._scrypt
    monkeypatch.setattr(auth, "_scrypt", lambda password, salt, log_n: costs.append(log_n) or real(password, salt, log_n))
    assert auth.check_password("nobody@example.com", "wrong-password") is None
    assert auth.check_password(email, "wrong-password") is None
    assert len(costs) == 2 and costs[0] == costs[1]  # one hash each, at the same cost


def test_old_password_hashes_still_work_and_are_upgraded(monkeypatch):
    email = new_account()
    salt = os.urandom(16)
    digest = hashlib.scrypt(PW.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    legacy = "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()  # the format before the cost was stored
    with identity_tx() as tx:
        tx.execute(text("UPDATE users SET password_hash = :h WHERE email = :e"), {"h": legacy, "e": email})
    monkeypatch.setattr(get_settings(), "password_log_n", 15)
    assert auth.verify_password(PW, legacy) and not auth.verify_password("wrong-password", legacy) and auth.needs_rehash(legacy)
    assert auth.check_password(email, PW) is not None
    with identity_tx() as tx:
        stored = tx.execute(text("SELECT password_hash FROM users WHERE email = :e"), {"e": email}).scalar()
    assert stored.startswith("scrypt$15$") and auth.verify_password(PW, stored) and not auth.needs_rehash(stored)
    assert not auth.verify_password(PW, "scrypt$99$AAAA$AAAA") and not auth.verify_password(PW, "garbage")

    # Until it is upgraded, a wrong guess at an old (cheaper) hash must not answer faster
    # than a guess at an address with no account, or the speed would give the account away.
    with identity_tx() as tx:
        tx.execute(text("UPDATE users SET password_hash = :h WHERE email = :e"), {"h": legacy, "e": email})
    auth._dummy_hash()
    costs = []
    real = auth._scrypt
    monkeypatch.setattr(auth, "_scrypt", lambda password, salt, log_n: costs.append(log_n) or real(password, salt, log_n))
    assert auth.check_password(email, "wrong-password") is None and costs == [14, 15]
    costs.clear()
    assert auth.check_password("nobody@example.com", "wrong-password") is None and costs == [15]


def test_email_addresses_are_checked_loosely_but_safely():
    assert auth.clean_email("  O'Brien@Example.IE ") == "o'brien@example.ie"
    for bad in ("no-at-sign", "a@b", "two@@example.com", "a b@example.com", "x@example.com\nBcc: y@example.com", "<x@example.com>", "x" * 250 + "@example.com"):
        with pytest.raises(Invalid):
            auth.clean_email(bad)


# ---- Sign-up is closed unless the server opens it ---------------------------------------


def test_sign_up_is_closed_unless_the_server_allows_it(monkeypatch):
    new_account()  # this server already has an account
    monkeypatch.setattr(get_settings(), "allow_signup", False)
    c = client()
    assert c.get("/api/auth/config").json()["signup"] is False
    form = {"shop_name": "Uninvited", "name": "Walk In", "email": f"walkin-{uuid4().hex[:6]}@example.com", "password": PW}
    r = c.post("/api/auth/signup", json=form)
    assert r.status_code == 403 and "closed" in r.json()["error"]["message"]
    monkeypatch.setattr(get_settings(), "allow_signup", True)
    assert client().get("/api/auth/config").json()["signup"] is True
    assert client().post("/api/auth/signup", json=form).status_code == 200


def test_closed_sign_up_is_enforced_where_the_account_is_made(monkeypatch, outbox):
    """Not only on the form: a link issued while sign-up was open (or to the runner-up in a
    race for a new server's first account) must not create an account once it is closed."""
    with pytest.raises(Forbidden, match="closed"):
        auth.signup(shop_name="Late", name="Late Comer", email=f"late-{uuid4().hex[:6]}@example.com", password=PW, first_account_only=True)
    email = f"pending-{uuid4().hex[:6]}@example.com"
    c = client()
    assert c.post("/api/auth/signup", json={"shop_name": "Pending", "name": "Pat Pending", "email": email, "password": PW}).json()["pending"] is True
    monkeypatch.setattr(get_settings(), "allow_signup", False)  # closed before the link is used
    r = c.post("/api/auth/verify", json={"token": outbox.token(), "password": PW})
    assert r.status_code == 403 and "closed" in r.json()["error"]["message"]
    with identity_tx() as tx:
        assert tx.execute(text("SELECT count(*) FROM users WHERE email = :e"), {"e": email}).scalar() == 0
    monkeypatch.setattr(get_settings(), "allow_signup", True)
    assert c.post("/api/auth/verify", json={"token": outbox.token(), "password": PW}).status_code == 200  # the refusal didn't burn the link


# ---- Scheduling overrides -------------------------------------------------------------


def plan_for(shop, service: str, employee: str, bay: str = "Bay 1", hour: int = 9, **vehicle):
    wo = shop.work_order([service], **vehicle)
    step = next(s for s in shop.q("services.list") if s["name"] == service)["steps"][0]
    line = shop.q("work_orders.get", {"id": wo["id"]})["lines"][0]
    return wo, {"work_order_id": wo["id"], "steps": [{"line_id": line["id"], "step_id": step["id"], "employee_id": employee,
                                                       "bay_id": shop.ids["bays"][bay], "start": iso(MON.replace(hour=hour))}]}


def jobs(shop, wo) -> list[dict]:
    return shop.q("work_orders.get", {"id": wo["id"]})["jobs"]


def drop_monday_shift(shop, employee: str) -> None:
    shift = shop.q("shifts.list", {"start": iso(MON), "end": iso(MON + timedelta(days=1)), "employee_id": employee})["shifts"][0]
    shop.run("shifts.delete", {"id": shift["id"]})


def test_a_reason_on_a_clean_booking_overrides_nothing(shop):
    gus = shop.employee("Gus General", [])
    shop.shifts(gus, MON)
    wo, plan = plan_for(shop, "Oil & filter change", gus)
    shop.run("schedule.book", {**plan, "override_reason": "just in case"})
    job = jobs(shop, wo)[0]
    assert job["override_reason"] is None and job["override_codes"] is None
    # So when the mechanic's shift goes, the job is flagged like any other.
    drop_monday_shift(shop, gus)
    assert jobs(shop, wo)[0]["status"] == "needs_reassignment"


def test_confirming_a_proposal_is_not_a_managers_authority(shop):
    gus = shop.employee("Gus General", [])
    shop.shifts(gus, MON)
    mechanic = shop.member("mechanic")
    shop.run("access.grant", {"user_id": str(mechanic.user_id), "vertical": "schedule"})
    wo, plan = plan_for(shop, "Oil & filter change", gus)
    # Through the assistant, with a reason attached. The plan breaks no rule yet, so the dry run passes.
    proposal = execute(mechanic.as_agent(), "schedule.book", {**plan, "override_reason": "trust me"})
    assert proposal["status"] == "pending" and proposal["change_request"]["needs"] == "self"
    drop_monday_shift(shop, gus)  # now it does break one
    # The mechanic may confirm their own proposals, but that is not an override by a manager.
    with pytest.raises(Forbidden, match="owner or advisor"):
        decide_change_request(mechanic, proposal["change_request"]["id"], True)
    assert jobs(shop, wo) == []
    # A manager's approval is, and the booking records exactly what it covered.
    assert decide_change_request(shop.owner, proposal["change_request"]["id"], True)["status"] == "applied"
    job = jobs(shop, wo)[0]
    assert job["override_reason"] == "trust me" and job["override_codes"] == ["NOT_ON_SHIFT"]


def overridden_hv_job(shop):
    """A high-voltage job booked for a qualified mechanic who isn't on shift: one overridable rule, overridden."""
    hana = shop.employee("Hana Hybrid", ["EV-HV", "ASE-L3"])
    wo, plan = plan_for(shop, "High-voltage battery service", hana, bay="Bay 2", powertrain="ev", make="Tesla", model="Model 3")
    with pytest.raises(Invalid) as e:
        execute(shop.owner, "schedule.book", plan)
    assert e.value.extra["can_override"] is True and [v["code"] for v in e.value.extra["violations"]] == ["NOT_ON_SHIFT"]
    shop.run("schedule.book", {**plan, "override_reason": "Coming in specially"})
    job = jobs(shop, wo)[0]
    assert job["status"] == "planned" and job["override_codes"] == ["NOT_ON_SHIFT"]
    return hana, wo


def test_an_override_never_covers_a_legally_required_certification(shop):
    hana, wo = overridden_hv_job(shop)
    # A re-check after an unrelated change leaves it alone: its one problem is the one a manager accepted.
    shop.run("employees.update", {"id": hana, "can_supervise": True})
    assert jobs(shop, wo)[0]["status"] == "planned"
    # Losing the legally required qualification is not something the override covered, or could.
    cert = next(c for c in next(e for e in shop.q("employees.list") if e["id"] == hana)["certs"] if c["code"] == "EV-HV")
    shop.run("certs.remove", {"id": cert["id"]})
    job = jobs(shop, wo)[0]
    assert job["status"] == "needs_reassignment" and "legally required" in job["problem"]


def test_an_override_covers_only_the_rules_it_named(shop):
    _, wo = overridden_hv_job(shop)
    closed = shop.run("bays.close", {"bay_id": shop.ids["bays"]["Bay 2"], "start": iso(MON.replace(hour=8)), "end": iso(MON.replace(hour=17))})
    assert closed["jobs_needing_reassignment"] == 1
    job = jobs(shop, wo)[0]
    assert job["status"] == "needs_reassignment" and "closed" in job["problem"]


def test_a_rule_that_can_be_overridden_cannot_hide_one_that_cannot(shop):
    gus = shop.employee("Gus General", [])  # no diagnostic certification (overridable), no high-voltage qualification (the law)
    shop.shifts(gus, MON)
    wo, plan = plan_for(shop, "Check-engine diagnosis", gus, powertrain="ev", make="Tesla", model="Model 3")
    with pytest.raises(Invalid) as e:
        execute(shop.owner, "schedule.book", {**plan, "override_reason": "Supervised by the owner"})
    assert e.value.extra["can_override"] is False and "legally required" in e.value.message
    assert {"CERT_MISSING", "CERT_REQUIRED_BY_LAW"} <= {v["code"] for v in e.value.extra["violations"]}
    assert jobs(shop, wo) == []


def test_moving_a_job_to_a_clean_slot_drops_its_override(shop):
    hana, wo = overridden_hv_job(shop)
    shop.shifts(hana, MON + timedelta(days=1), days=1)
    job = jobs(shop, wo)[0]
    moved = shop.run("schedule.move", {"id": job["id"], "start": iso((MON + timedelta(days=1)).replace(hour=9)), "override_reason": "not needed"})
    assert moved["override_reason"] is None and moved["override_codes"] is None


# ---- Who sees the history and change-request previews -----------------------------------


def test_every_audited_table_has_an_area():
    """A table missing from ENTITY_AREA is hidden from non-managers: make that a decision, not an accident."""
    audited = {t.name for t in Base.metadata.sorted_tables if t.name not in rls.NOT_AUDITED and t.name not in rls.NO_RLS}
    assert audited - set(ENTITY_AREA) == set()


def test_history_follows_each_areas_permissions(shop, fake_call):
    mechanic = shop.member("mechanic")
    cid, _ = shop.customer_vehicle()
    shop.run("shop.update", {"phone": "555-0100"})
    shop.run("access.grant", {"user_id": str(mechanic.user_id), "vertical": "inventory"})
    proposal = execute(mechanic, "customers.update", {"id": cid, "notes": "Call before 5pm"})["change_request"]
    decide_change_request(shop.owner, proposal["id"], True)
    shop.run("communications.ingest_transcript", fake_call)

    everything = {r["entity_type"] for r in shop.q("history.list", {"limit": 500})}
    assert {"shops", "memberships", "invites", "permission_grants", "change_requests", "calls", "call_transcripts", "customers"} <= everything

    seen = run_query(mechanic, "history.list", {"limit": 500})
    kinds = {r["entity_type"] for r in seen}
    assert "customers" in kinds and "vehicles" in kinds
    # Settings, who has access to what, other people's proposals and phone calls are not theirs to read.
    assert not kinds & {"shops", "memberships", "invites", "permission_grants", "access_requests", "change_requests",
                        "integration_credentials", "calls", "call_transcripts"}
    assert not any((r["after"] or r["before"] or {}).get("kind") == "call_transcript" for r in seen)
    assert "Phone call with" not in json.dumps(seen)
    for hidden in ("shops", "change_requests", "calls"):
        assert run_query(mechanic, "history.list", {"entity_type": hidden}) == []

    # Once the shop lets mechanics read calls, their history follows.
    shop.run("shop.update", {"settings": {"mechanics_can_read_calls": True}})
    assert {"calls", "call_transcripts"} <= {r["entity_type"] for r in run_query(mechanic, "history.list", {"limit": 500})}


def test_the_webhook_address_is_never_written_to_the_history(shop):
    hook_id = shop.q("shop.get")["hook_id"]
    shop.run("shop.update", {"phone": "555-0100"})
    rows = shop.q("history.list", {"entity_type": "shops"})
    assert rows and all("hook_id" not in (r["after"] or {}) and "hook_id" not in (r["before"] or {}) for r in rows)
    assert hook_id not in history_text(shop)
    # Rows recorded before the column was excluded are cleaned up whenever the guarantees are (re)installed.
    engine = create_engine(OWNER_URL)
    with engine.begin() as conn:
        conn.execute(text("UPDATE audit_log SET after = after || jsonb_build_object('hook_id', 'old-leak') WHERE entity_type = 'shops' AND shop_id = :s"),
                     {"s": str(shop.shop_id)})
        rls.install(conn)
    engine.dispose()
    assert "old-leak" not in history_text(shop)


def test_a_proposals_preview_shows_only_what_the_viewer_may_see(shop):
    mechanic = shop.member("mechanic")
    cid, _ = shop.customer_vehicle()
    proposal = execute(mechanic, "customers.update", {"id": cid, "notes": "Call before 5pm"})["change_request"]
    assert proposal["preview_hidden"] == 0 and proposal["preview"][0]["entity_type"] == "customers"
    # Suppose the dry run had also touched a phone call and the shop's settings.
    extra = [{"entity_type": "calls", "entity_id": str(uuid4()), "op": "update", "before": {"summary": "private"}, "after": {"summary": "private"}},
             {"entity_type": "shops", "entity_id": str(shop.shop_id), "op": "update", "before": {}, "after": {"name": "x"}}]
    with tenant_tx(shop.owner, command="test.preview") as tx:
        tx.execute(text("UPDATE change_requests SET preview = preview || CAST(:extra AS jsonb) WHERE id = :id"),
                   {"extra": json.dumps(extra), "id": proposal["id"]})
    mine = run_query(mechanic, "change_requests.list")[0]
    assert [p["entity_type"] for p in mine["preview"]] == ["customers"] and mine["preview_hidden"] == 2
    full = shop.q("change_requests.list")[0]
    assert [p["entity_type"] for p in full["preview"]] == ["customers", "calls", "shops"] and full["preview_hidden"] == 0
    # The preview is a copy of other rows, so it is not copied again into the history.
    assert "private" not in history_text(shop)


# ---- Deleting really deletes ------------------------------------------------------------


@pytest.fixture
def fake_call():
    from shoppi.domain.communications import set_extractor

    set_extractor(lambda _text: None)
    yield {"provider": "phone", "external_id": f"call-{uuid4().hex[:8]}", "from_number": "+1 (555) 201-7788",
           "segments": [{"speaker": "Customer", "text": "This is Laura Lane, my Bronco makes a grinding noise."}]}
    set_extractor(None)


def test_deleting_a_call_removes_its_words_from_the_history_too(shop, fake_call):
    call = shop.run("communications.ingest_transcript", fake_call)
    assert "grinding noise" in history_text(shop) and "555) 201-7788" in history_text(shop)
    shop.run("calls.delete", {"id": call["id"]})
    after = history_text(shop)
    assert "grinding noise" not in after and "201-7788" not in after and "Phone call with" not in after
    # What stays is the record that it existed and who deleted it.
    rows = shop.q("history.list", {"entity_type": "calls", "entity_id": call["id"]})
    assert [r["op"] for r in rows] == ["delete", "insert"] and rows[0]["actor_name"] == "Olive Owner"
    assert rows[0]["before"] == {"id": call["id"], "redacted": True}


def test_call_retention_also_clears_the_history(shop, fake_call):
    old = shop.run("communications.ingest_transcript", {**fake_call, "started_at": "2020-01-01T10:00:00"})
    shop.run("shop.update", {"settings": {"call_retention_days": 30}})
    shop.run("communications.ingest_transcript", {**fake_call, "external_id": "call-new", "segments": [{"speaker": "Customer", "text": "A newer call."}]})
    assert [c["id"] for c in shop.q("calls.list")] != [] and old["id"] not in [c["id"] for c in shop.q("calls.list")]
    after = history_text(shop)
    assert "grinding noise" not in after and "A newer call." in after


def test_deleting_a_customer_removes_them_from_the_history_and_from_pending_proposals(shop):
    mechanic = shop.member("mechanic")
    customer = shop.run("customers.create", {"name": "Zelda Zimmermann", "phone": "555-867-5309", "notes": "gate code 4411"})
    vehicle = shop.run("vehicles.create", {"customer_id": customer["id"], "year": 2021, "make": "Ford", "model": "F-150", "vin": "1FTFW1E50MFA00001"})
    wo = shop.run("work_orders.create", {"customer_id": customer["id"], "vehicle_id": vehicle["id"], "concern": "Zelda says it pulls left"})
    proposal = execute(mechanic, "customers.update", {"id": customer["id"], "notes": "new gate code 9922"})["change_request"]
    keep = shop.run("customers.create", {"name": "Kept Customer", "phone": "555-000-1111"})
    before = history_text(shop)
    assert all(s in before for s in ("Zelda Zimmermann", "867-5309", "gate code 4411", "1FTFW1E50MFA00001", "pulls left"))

    shop.run("customers.delete", {"id": customer["id"]})
    after = history_text(shop)
    for gone in ("Zelda", "867-5309", "gate code 4411", "1FTFW1E50MFA00001", "pulls left", "9922"):
        assert gone not in after, gone
    assert "Kept Customer" in after  # nobody else's history is touched
    rows = shop.q("history.list", {"entity_type": "customers", "entity_id": customer["id"]})
    assert rows[0]["op"] == "delete" and rows[0]["actor_name"] == "Olive Owner" and rows[0]["before"]["redacted"] is True
    assert shop.q("history.list", {"entity_type": "work_orders", "entity_id": wo["id"]})[0]["before"]["redacted"] is True
    kept = shop.q("history.list", {"entity_type": "customers", "entity_id": keep["id"]})
    assert kept[0]["after"]["name"] == "Kept Customer"
    # The pending proposal about them is closed, and its copy of their details blanked.
    assert shop.q("change_requests.list") == []
    closed = shop.q("change_requests.list", {"status": "stale"})[0]
    assert closed["id"] == proposal["id"] and closed["args"] == {"redacted": True}
    assert closed["preview"][0]["redacted"] is True and "before" not in closed["preview"][0]
    with tenant_tx(shop.owner) as tx:
        assert "9922" not in json.dumps([list(r) for r in tx.execute(text("SELECT args, preview, result FROM change_requests"))], default=str)


def test_history_can_only_be_blanked_for_rows_that_are_gone(shop):
    cid, vid = shop.customer_vehicle()
    employee = shop.employee("Gus General", [])
    with pytest.raises(DBAPIError, match="still exist"):  # not the history of live data
        with tenant_tx(shop.owner, command="test") as tx:
            tx.execute(text("SELECT redact_audit('customers', CAST(:ids AS uuid[]))"), {"ids": [cid]})
    with pytest.raises(DBAPIError, match="cannot be redacted"):  # and not tables outside the short list
        with tenant_tx(shop.owner, command="test") as tx:
            tx.execute(text("SELECT redact_audit('employees', CAST(:ids AS uuid[]))"), {"ids": [employee]})
    with pytest.raises(DBAPIError, match="outside a shop"):
        with identity_tx() as tx:
            tx.execute(text("SELECT redact_audit('customers', CAST(:ids AS uuid[]))"), {"ids": [cid]})
    assert shop.q("history.list", {"entity_type": "customers", "entity_id": cid})[0]["after"]["id"] == cid


def test_a_temporary_table_cannot_stand_in_for_the_real_one(shop):
    """Postgres looks in a session's temporary schema first unless told otherwise. The
    functions that run as the schema owner must not be fooled by a look-alike table."""
    cid, _ = shop.customer_vehicle()
    # An empty temporary "customers" would make a live customer look deleted to the guard.
    with pytest.raises(DBAPIError, match="still exist"):
        with tenant_tx(shop.owner, command="test") as tx:
            tx.execute(text("CREATE TEMP TABLE customers (shop_id uuid, id uuid) ON COMMIT DROP"))
            tx.execute(text("GRANT ALL ON pg_temp.customers TO PUBLIC"))
            tx.execute(text("SELECT redact_audit('customers', CAST(:ids AS uuid[]))"), {"ids": [cid]})
    assert shop.q("history.list", {"entity_type": "customers", "entity_id": cid})[0]["after"]["id"] == cid
    # A temporary "audit_log" would swallow the history of whatever is written next.
    new_id = str(uuid4())
    with tenant_tx(shop.owner, command="test") as tx:
        tx.execute(text("CREATE TEMP TABLE audit_log (LIKE public.audit_log INCLUDING DEFAULTS) ON COMMIT DROP"))
        tx.execute(text("GRANT ALL ON pg_temp.audit_log TO PUBLIC"))
        tx.execute(text("INSERT INTO public.customers (id, shop_id, name) VALUES (:i, :s, 'Written during the trick')"), {"i": new_id, "s": str(shop.shop_id)})
        assert tx.execute(text("SELECT count(*) FROM pg_temp.audit_log")).scalar() == 0
    rows = shop.q("history.list", {"entity_type": "customers", "entity_id": new_id})
    assert len(rows) == 1 and rows[0]["after"]["name"] == "Written during the trick"


def test_one_shop_cannot_blank_anothers_history(shop, other_shop):
    theirs, _ = other_shop.customer_vehicle()
    with tenant_tx(shop.owner, command="test") as tx:  # the id doesn't exist *in this shop*, so the guard passes...
        assert tx.execute(text("SELECT redact_audit('customers', CAST(:ids AS uuid[]))"), {"ids": [theirs]}).scalar() == 0
    row = other_shop.q("history.list", {"entity_type": "customers", "entity_id": theirs})[0]
    assert "redacted" not in row["after"] and row["after"]["name"]  # ...and nothing of theirs was touched


def chat_once(c, message="hello", thread_id=None) -> str:
    body = {"message": message, **({"thread_id": thread_id} if thread_id else {})}
    events = [json.loads(line[6:]) for line in c.post("/api/chat", json=body).text.splitlines() if line.startswith("data: ")]
    assert [e for e in events if e["type"] == "error"] == []
    return events[0]["thread_id"]


def scripted(n: int = 6):
    from shoppi.agent.build import build_agent

    return build_agent(ScriptedChatModel(script=[AIMessage(content=f"Answer {i}.") for i in range(n)], seen=[]))


def test_a_conversation_can_be_deleted_with_everything_the_assistant_remembered():
    from shoppi.agent.memory import thread_key

    agent = scripted()
    c = logged_in(new_account(), agent=agent)
    actor = auth.resolve_session(c.cookies.get("shoppi_session"))
    thread = chat_once(c, "Who is Laura Lane?")
    keep = chat_once(c, "Something else")

    def stored(t) -> int:
        return len((agent.get_state({"configurable": {"thread_id": thread_key(actor, t)}}).values or {}).get("messages", []))

    assert len(c.get(f"/api/chat/threads/{thread}").json()["data"]) == 2 and stored(thread) == 2
    assert c.delete(f"/api/chat/threads/{thread}").status_code == 200
    assert c.get(f"/api/chat/threads/{thread}").status_code == 404
    assert [t["id"] for t in c.get("/api/chat/threads").json()["data"]] == [keep]
    assert stored(thread) == 0 and stored(keep) == 2  # not just unlisted: what the assistant stored is gone
    assert c.delete(f"/api/chat/threads/{uuid4()}").status_code == 404
    other = logged_in(new_account(), agent=scripted())
    assert other.delete(f"/api/chat/threads/{keep}").status_code == 404  # someone else's conversation
    assert stored(keep) == 2


def test_idle_conversations_expire(monkeypatch):
    agent = scripted()
    c = logged_in(new_account(), agent=agent)
    old, fresh = chat_once(c, "An old question"), chat_once(c, "A recent question")
    actor = auth.resolve_session(c.cookies.get("shoppi_session"))
    from shoppi.agent.memory import thread_key

    def stored(thread) -> int:
        return len((agent.get_state({"configurable": {"thread_id": thread_key(actor, thread)}}).values or {}).get("messages", []))

    assert stored(old) == 2 and stored(fresh) == 2
    # updated_at is maintained by a trigger, so backdating it takes the schema owner.
    engine = create_engine(OWNER_URL)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE chat_threads DISABLE TRIGGER trg_touch"))
        conn.execute(text("UPDATE chat_threads SET updated_at = now() - interval '200 days' WHERE id = :id"), {"id": old})
        conn.execute(text("ALTER TABLE chat_threads ENABLE TRIGGER trg_touch"))
    engine.dispose()
    assert [t["id"] for t in c.get("/api/chat/threads").json()["data"]] == [fresh]
    assert stored(old) == 0 and stored(fresh) == 2
    # Using a conversation counts as activity.
    monkeypatch.setattr(get_settings(), "chat_retention_days", 0)
    assert chat_once(c, "And another thing", thread_id=fresh) == fresh


def test_disabling_a_member_deletes_their_conversations(shop):
    from sqlalchemy import select

    from shoppi.db.models import ChatThread

    mechanic = shop.member("mechanic")
    with tenant_tx(mechanic, command="chat.message", vertical="self") as tx:
        tx.add(ChatThread(user_id=mechanic.user_id, title="Parts for the Bronco"))
    with tenant_tx(shop.owner, command="chat.message", vertical="self") as tx:
        tx.add(ChatThread(user_id=shop.owner.user_id, title="The owner's own"))
    member = next(m for m in shop.q("members.list")["members"] if m["user_id"] == str(mechanic.user_id))
    shop.run("members.update", {"membership_id": member["id"], "status": "disabled"})
    with tenant_tx(shop.owner) as tx:
        assert [t.title for t in tx.scalars(select(ChatThread))] == ["The owner's own"]


def test_stored_conversations_are_swept_when_idle():
    """The sweep works on LangGraph's own tables, which only exist once scripts/migrate.py has run."""
    from shoppi.agent import memory

    with identity_tx() as tx:
        if tx.execute(text("SELECT to_regclass('public.checkpoints')")).scalar() is None:
            pytest.skip("assistant conversation tables are not installed in the test database")
    stale, live = f"sweep-{uuid4().hex}", f"sweep-{uuid4().hex}"
    now = datetime.now(timezone.utc)
    with identity_tx() as tx:
        for thread, ts in ((stale, now - timedelta(days=120)), (live, now - timedelta(days=5))):
            tx.execute(text("INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) VALUES (:t, 'c1', CAST(:c AS jsonb))"),
                       {"t": thread, "c": json.dumps({"ts": ts.isoformat()})})
            tx.execute(text("INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx, channel, blob) VALUES (:t, 'c1', 't', 0, 'messages', 'x')"), {"t": thread})
    assert memory.sweep_idle(90) >= 1 and memory.sweep_idle(0) == 0
    with identity_tx() as tx:
        left = {r[0] for r in tx.execute(text("SELECT thread_id FROM checkpoints WHERE thread_id IN (:a, :b)"), {"a": stale, "b": live})}
        writes = {r[0] for r in tx.execute(text("SELECT thread_id FROM checkpoint_writes WHERE thread_id IN (:a, :b)"), {"a": stale, "b": live})}
        tx.execute(text("DELETE FROM checkpoints WHERE thread_id = :t"), {"t": live})
        tx.execute(text("DELETE FROM checkpoint_writes WHERE thread_id = :t"), {"t": live})
    assert left == {live} and writes == {live}


# ---- Owners and advisors ---------------------------------------------------------------


def membership(shop, actor) -> dict:
    return next(m for m in shop.q("members.list")["members"] if m["user_id"] == str(actor.user_id))


def test_only_an_owner_decides_who_owns_the_shop(shop):
    advisor, mechanic = shop.member("advisor"), shop.member("mechanic")
    owner_row = membership(shop, shop.owner)
    for change in ({"membership_id": owner_row["id"], "status": "disabled"}, {"membership_id": owner_row["id"], "role": "mechanic"},
                   {"membership_id": membership(shop, mechanic)["id"], "role": "owner"}):
        with pytest.raises(Forbidden, match="Only an owner"):
            execute(advisor, "members.update", change)
    with pytest.raises(Forbidden, match="Only an owner"):
        execute(advisor, "members.invite", {"email": "friend@example.com", "role": "owner"})
    assert membership(shop, shop.owner)["role"] == "owner" and membership(shop, shop.owner)["status"] == "active"
    # Advisors still run the team day to day.
    assert execute(advisor, "members.update", {"membership_id": membership(shop, mechanic)["id"], "role": "advisor"})["status"] == "applied"
    assert execute(advisor, "members.invite", {"email": "helper@example.com", "role": "mechanic"})["status"] == "applied"
    # An owner can do all of it.
    shop.run("members.invite", {"email": "partner@example.com", "role": "owner"})
    shop.run("members.update", {"membership_id": membership(shop, advisor)["id"], "role": "owner"})
    assert membership(shop, advisor)["role"] == "owner"


def test_a_shop_always_keeps_an_active_owner(shop):
    second = shop.member("owner")
    first_row, second_row = membership(shop, shop.owner), membership(shop, second)
    # With two owners, one can step the other down...
    assert execute(second, "members.update", {"membership_id": first_row["id"], "role": "advisor"})["status"] == "applied"
    # ...but the last one can't be removed, by themselves or anyone.
    with pytest.raises(Invalid, match="at least one active owner"):
        execute(second, "members.update", {"membership_id": second_row["id"], "role": "advisor"})
    with pytest.raises(Invalid):
        execute(second, "members.update", {"membership_id": second_row["id"], "status": "disabled"})
    assert membership(shop, second)["role"] == "owner"


def test_a_leftover_invite_cannot_undo_what_was_decided_about_a_member(shop):
    from shoppi.core.commands import Conflict, NotFound

    email = f"twice-{uuid4().hex[:6]}@example.com"
    as_mechanic = shop.run("members.invite", {"email": email, "role": "mechanic"})["link"].rsplit("/", 1)[1]
    as_advisor = shop.run("members.invite", {"email": email, "role": "advisor"})["link"].rsplit("/", 1)[1]  # sent before the first was used
    token, _ = auth.accept_invite(as_mechanic, "Twice Invited", PW)
    member = auth.resolve_session(token)
    assert member.role == "mechanic"
    # Joining spends every invite for that address: the second one can't promote them later...
    with pytest.raises(NotFound):
        auth.accept_invite(as_advisor, "", PW)
    # ...or switch their login back on after it has been disabled.
    shop.run("members.update", {"membership_id": membership(shop, member)["id"], "status": "disabled"})
    with pytest.raises(Conflict):
        shop.run("members.invite", {"email": email, "role": "advisor"})
    assert membership(shop, member)["status"] == "disabled" and membership(shop, member)["role"] == "mechanic"


# ---- Response headers ------------------------------------------------------------------


def test_every_response_carries_the_security_headers(monkeypatch):
    c = client()
    for r in (c.get("/api/health"), c.get("/api/auth/me"), c.get("/"), c.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})):
        csp = r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "script-src 'self'" in csp and "object-src 'none'" in csp
        assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer" and "strict-transport-security" not in r.headers
    assert c.get("/api/auth/me").headers["cache-control"] == "no-store"
    too_big = c.post("/api/auth/login", content=b"x" * (MAX_SMALL_BYTES + 1))
    assert too_big.status_code == 413 and too_big.headers["x-frame-options"] == "DENY"  # rejections included

    monkeypatch.setattr(get_settings(), "cookie_secure", True)
    monkeypatch.setattr(get_settings(), "frame_ancestors", "'self' https://intranet.example")
    served_over_https = client().get("/api/health")
    assert "max-age=" in served_over_https.headers["strict-transport-security"]
    assert "frame-ancestors 'self' https://intranet.example" in served_over_https.headers["content-security-policy"]
    assert "x-frame-options" not in served_over_https.headers


def test_an_unexpected_failure_still_answers_in_the_apis_shape_with_headers(monkeypatch):
    email = new_account()
    c = TestClient(create_app(), headers=H, raise_server_exceptions=False)
    assert c.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200

    def boom(_user_id):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(auth, "memberships_for", boom)
    r = c.get("/api/auth/me")
    assert r.status_code == 500 and r.json()["error"]["code"] == "server_error" and "secret" not in r.text
    assert r.headers["x-frame-options"] == "DENY" and "content-security-policy" in r.headers


# ---- The web process never holds the schema owner's credentials ---------------------------


def test_the_owner_database_url_is_not_a_web_setting(tmp_path, monkeypatch):
    from shoppi import config

    assert not hasattr(get_settings(), "database_owner_url")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SHOPPI_DATABASE_OWNER_URL", raising=False)
    assert "shoppi_owner_dev" in config.owner_database_url()  # nothing configured: the local-development default
    (tmp_path / ".env").write_text("SHOPPI_DATABASE_URL=postgresql+psycopg://app@db/shoppi\nSHOPPI_DATABASE_OWNER_URL=postgresql+psycopg://legacy@db/shoppi\n")
    assert config.owner_database_url() == "postgresql+psycopg://legacy@db/shoppi"  # older setups keep working
    (tmp_path / ".env.migrate").write_text('SHOPPI_DATABASE_OWNER_URL="postgresql+psycopg://owner@db/shoppi"\n')
    assert config.owner_database_url() == "postgresql+psycopg://owner@db/shoppi"
    monkeypatch.setenv("SHOPPI_DATABASE_OWNER_URL", "postgresql+psycopg://env@db/shoppi")
    assert config.owner_database_url() == "postgresql+psycopg://env@db/shoppi"


def test_split_env_moves_the_owner_url_out_of_the_web_apps_env_file(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from pathlib import Path

    from shoppi import config

    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "split_env.sh"
    shutil.copy(Path(__file__).resolve().parent.parent / "scripts" / "split_env.sh", script)

    def run():
        return subprocess.run(["bash", str(script)], capture_output=True, text=True)

    env, migrate = tmp_path / ".env", tmp_path / ".env.migrate"
    env.write_text('SHOPPI_BASE_URL=https://shop.example\nexport SHOPPI_DATABASE_OWNER_URL="postgresql+psycopg://owner:p#w@db/shoppi"\n'
                   "# SHOPPI_DATABASE_OWNER_URL=an-old-commented-line\nSHOPPI_TOKEN_KEY=abc")  # no final newline
    env.chmod(0o755)
    assert run().returncode == 0
    assert env.read_text() == "SHOPPI_BASE_URL=https://shop.example\n# SHOPPI_DATABASE_OWNER_URL=an-old-commented-line\nSHOPPI_TOKEN_KEY=abc\n"
    assert migrate.read_text() == 'SHOPPI_DATABASE_OWNER_URL="postgresql+psycopg://owner:p#w@db/shoppi"\n'
    assert (env.stat().st_mode & 0o777, migrate.stat().st_mode & 0o777) == (0o600, 0o600)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SHOPPI_DATABASE_OWNER_URL", raising=False)
    assert config.owner_database_url() == "postgresql+psycopg://owner:p#w@db/shoppi"  # read back exactly as .env would have been

    before = (env.read_text(), migrate.read_text())
    assert run().returncode == 0 and (env.read_text(), migrate.read_text()) == before  # nothing left to do

    # The same value in both: the copy in .env goes. Different values: stop and change nothing.
    env.write_text(before[0] + 'SHOPPI_DATABASE_OWNER_URL="postgresql+psycopg://owner:p#w@db/shoppi"\n')
    assert run().returncode == 0 and env.read_text() == before[0]
    env.write_text(before[0] + "SHOPPI_DATABASE_OWNER_URL=postgresql+psycopg://someone-else@db/shoppi\n")
    conflicted = env.read_text()
    result = run()
    assert result.returncode == 1 and "not identically" in result.stderr
    assert env.read_text() == conflicted and migrate.read_text() == before[1]
