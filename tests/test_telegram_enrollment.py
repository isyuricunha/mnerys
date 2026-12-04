"""Browser ↔ private Telegram pairing and lifetime fences on disposable SQL."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from core.database import Base, Session, TelegramEnrollment, TelegramSessionLink
from src.gateway_admission import AdmissionDenied, AdmittedSession, GatewayAdmission, Principal
from src.session_repository import SessionOwnership
from src.telegram_enrollment import SqlTelegramEnrollment, TelegramEnrollmentDenied
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_postgresql_engine
from src.telegram_ingress import (
    TelegramBinding, TelegramIngressDenied, TelegramPairingClaim, accept_telegram_update, read_telegram_pairing_claim,
)


BOT = 102201
ALICE_ID = (1 << 45) + 123
SECRET = "fixture-only-secret"


@pytest.fixture(params=["SQLite", "PostgreSQL17"])
def store(tmp_path, request):
    if request.param == "PostgreSQL17":
        dsn = os.getenv("MNERYS_M21_PG_TEST_DSN")
        if not dsn or os.getenv("MNERYS_M21_PG_TEST_ISOLATED") != "1":
            pytest.skip("Disposable PostgreSQL 17 fixture not supplied")
        engine = isolated_postgresql_engine(dsn)
    else:
        engine = create_engine("sqlite:///" + str(tmp_path / "telegram.sqlite"))
    tables = [Session.__table__, TelegramEnrollment.__table__, TelegramSessionLink.__table__]
    Base.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as db:
        for identifier, owner in (("one", "alice"), ("another", "alice"), ("two", "bob")):
            db.add(Session(id=identifier, name=identifier, endpoint_url="https://example.invalid", owner=owner,
                           model="test", incarnation_id=f"{identifier}-epoch"))
    wall_clock = [100_000]
    enrollment = SqlTelegramEnrollment(factory, BOT, clock=lambda: wall_clock[0])
    try:
        yield enrollment, factory, wall_clock
    finally:
        try:
            Base.metadata.drop_all(engine, tables=tables)
        finally:
            engine.dispose()


def _proof(owner="alice", session_id="one", kind="browser"):
    return GatewayAdmission().admit(
        Principal(owner, kind, frozenset({"chat"})), session_id, lambda _: SessionOwnership(owner_id=owner),
    )


def _update(code, actor=ALICE_ID, **overrides):
    return {"update_id": 42, "message": {
        "message_id": 1, "date": 420, "from": {"id": actor, "is_bot": False},
        "chat": {"id": actor, "type": "private"}, "text": f"/start {code}",
    } | overrides}


def _claim(offer, actor=ALICE_ID, *, bot_id=BOT):
    return read_telegram_pairing_claim(
        _update(offer.start_code, actor), bot_id=bot_id, presented_secret=SECRET, configured_secret=SECRET,
    )


def test_browser_and_telegram_proof_link_one_exact_route_across_restart(store):
    enrollment, db_factory, wall_clock = store
    proof = _proof()
    offer = enrollment.begin(proof)
    assert len(offer.start_code) == 43
    assert offer.start_code not in repr(offer)
    assert offer.expires_at == wall_clock[0] + 300
    pending = enrollment.claim(_claim(offer))
    assert pending.verification_code not in repr(pending)
    with db_factory() as db:
        row = db.get(TelegramEnrollment, offer.id)
        assert row.claim_digest != offer.start_code
        assert row.confirmation_digest != pending.verification_code
    assert enrollment.get((ALICE_ID, ALICE_ID, None)) is None  # Claim is not activation.
    for principal in (_proof("bob", "two"), _proof("alice", "another"), _proof(kind="bearer")):
        with pytest.raises(TelegramEnrollmentDenied):
            enrollment.confirm(principal, offer.id, pending.verification_code)
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.confirm(proof, offer.id, "A" * 12)
    linked = enrollment.confirm(proof, offer.id, pending.verification_code)
    assert linked == TelegramBinding("alice", "one", "one-epoch", wall_clock[0], linked.link_id)
    assert len(linked.link_id) == 32
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.confirm(proof, offer.id, pending.verification_code)

    restarted = SqlTelegramEnrollment(db_factory, BOT)
    scope = (ALICE_ID, ALICE_ID, None)
    assert restarted.get(scope) == linked
    next_update = _update(offer.start_code, text="Continue in this session")
    parsed = accept_telegram_update(next_update, bot_id=BOT, presented_secret=SECRET, configured_secret=SECRET, bindings=restarted)
    assert parsed.binding == restarted.get(scope)
    assert restarted.get((ALICE_ID, ALICE_ID, 5)) is None
    assert restarted.get((ALICE_ID, -21, None)) is None
    assert SqlTelegramEnrollment(db_factory, BOT + 1).get(scope) is None
    assert accept_telegram_update(_update(offer.start_code), bot_id=BOT, presented_secret=SECRET,
                                  configured_secret=SECRET, bindings=restarted) is None


def test_pairing_rejects_wrong_origin_delegation_expiry_and_unissued_proofs(store):
    enrollment, factory, wall_clock = store
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.begin(_proof(kind="bearer"))
    with pytest.raises(AdmissionDenied):
        enrollment.begin(AdmittedSession(Principal("alice", "browser"), "one"))
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.begin(_proof("bob", "one"))
    offer = enrollment.begin(_proof())
    for bad in (
        _update(offer.start_code, chat={"id": -44, "type": "group"}),
        _update(offer.start_code, message_thread_id=5),
        _update(offer.start_code, forward_origin={}),
        _update(offer.start_code, **{"from": {"id": ALICE_ID, "is_bot": True}}),
    ):
        with pytest.raises(TelegramIngressDenied):
            read_telegram_pairing_claim(bad, bot_id=BOT, presented_secret=SECRET, configured_secret=SECRET)
    with pytest.raises(TelegramIngressDenied):
        read_telegram_pairing_claim(_update(offer.start_code), bot_id=BOT, presented_secret="wrong", configured_secret=SECRET)
    for bad_proof in (TelegramPairingClaim(BOT, ALICE_ID, offer.start_code), replace(_claim(offer), sender_id=44)):
        with pytest.raises(TelegramIngressDenied):
            enrollment.claim(bad_proof)
    with pytest.raises(TelegramEnrollmentDenied):
        SqlTelegramEnrollment(factory, BOT + 1, clock=lambda: wall_clock[0]).claim(_claim(offer))
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.claim(_claim(offer, bot_id=BOT + 1))
    wall_clock[0] = offer.expires_at
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.claim(_claim(offer))


def test_concurrent_bot_claims_only_get_one_confirmation_code(store):
    enrollment, _, _ = store
    offer = enrollment.begin(_proof())

    def redeem(actor):
        try:
            return enrollment.claim(_claim(offer, actor))
        except TelegramEnrollmentDenied:
            return None

    with ThreadPoolExecutor(max_workers=2) as threads:
        result = list(threads.map(redeem, [ALICE_ID, 52]))
    assert sum(item is not None for item in result) == 1


def test_stale_session_does_not_come_back_after_recreation_and_owner_can_revoke(store):
    enrollment, factory, _ = store
    proof = _proof()
    offer = enrollment.begin(proof)
    active = enrollment.claim(_claim(offer))
    linked = enrollment.confirm(proof, offer.id, active.verification_code)
    assert linked.incarnation_id == "one-epoch"
    pending = enrollment.begin(proof)
    confirm_pending = enrollment.claim(_claim(pending, 55))
    with factory.begin() as db:
        db.get(Session, "one").incarnation_id = "new-epoch"
    assert enrollment.get((ALICE_ID, ALICE_ID, None)) is None
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.confirm(proof, pending.id, confirm_pending.verification_code)
    fresh = enrollment.begin(_proof("bob", "two"))
    before = enrollment.claim(_claim(fresh))
    with pytest.raises(TelegramEnrollmentDenied, match="unlinked"):
        enrollment.confirm(_proof("bob", "two"), fresh.id, before.verification_code)
    revoke = {"expected_session_id": "one", "expected_incarnation_id": "one-epoch",
              "expected_link_id": linked.link_id}
    assert not enrollment.revoke(_proof("bob", "two"), ALICE_ID, **revoke)
    assert not enrollment.revoke(proof, ALICE_ID, **(revoke | {"expected_incarnation_id": "new-epoch"}))
    assert enrollment.revoke(_proof("alice", "another"), ALICE_ID, **revoke)
    assert not enrollment.revoke(proof, ALICE_ID, **revoke)


def test_unlink_invalidates_only_pending_confirmations_for_the_revoked_owner_route(store):
    enrollment, factory, wall_clock = store
    scope = (ALICE_ID, ALICE_ID, None)
    owner = _proof()
    another = _proof("alice", "another")
    bob = _proof("bob", "two")
    other_bot = SqlTelegramEnrollment(factory, BOT + 1, clock=lambda: wall_clock[0])

    def claimed(principal, sender=ALICE_ID, *, pairing=enrollment):
        offer = pairing.begin(principal)
        receipt = pairing.claim(_claim(offer, sender, bot_id=pairing.bot_id))
        return offer.id, receipt.verification_code

    linked = enrollment.confirm(owner, *claimed(owner))
    stale = claimed(another)
    same_owner_different_sender = claimed(owner, 83)
    other_owner = claimed(bob)
    other_bot_offer = claimed(owner, pairing=other_bot)
    unlink = {
        "expected_session_id": "one",
        "expected_incarnation_id": "one-epoch",
        "expected_link_id": linked.link_id,
    }

    assert not enrollment.revoke(bob, ALICE_ID, **unlink)
    assert not enrollment.revoke(another, ALICE_ID, **(unlink | {"expected_link_id": "b" * 32}))
    with factory() as db:
        assert db.get(TelegramEnrollment, stale[0]) is not None
    assert enrollment.get(scope) == linked
    assert enrollment.revoke(another, ALICE_ID, **unlink)

    restarted = SqlTelegramEnrollment(factory, BOT, clock=lambda: wall_clock[0])
    with pytest.raises(TelegramEnrollmentDenied, match="could not be confirmed"):
        restarted.confirm(another, *stale)
    assert restarted.get(scope) is None
    with factory() as db:
        for preserved in (same_owner_different_sender, other_owner, other_bot_offer):
            assert db.get(TelegramEnrollment, preserved[0]) is not None

    new_link = restarted.confirm(another, *claimed(another, pairing=restarted))
    assert new_link.link_id != linked.link_id
    assert restarted.get(scope) == new_link
    assert not restarted.revoke(another, ALICE_ID, **unlink)
    assert restarted.get(scope) == new_link


def test_unlink_rolls_back_if_pending_confirmation_cleanup_fails(store):
    enrollment, factory, _ = store
    owner = _proof()
    prior = enrollment.begin(owner)
    confirmed = enrollment.claim(_claim(prior))
    link = enrollment.confirm(owner, prior.id, confirmed.verification_code)
    pending = enrollment.begin(owner)
    enrollment.claim(_claim(pending))

    def fail_cleanup(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("DELETE FROM telegram_enrollments"):
            raise SQLAlchemyError("synthetic cleanup failure")

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", fail_cleanup)
    try:
        with pytest.raises(SQLAlchemyError, match="synthetic cleanup failure"):
            enrollment.revoke(
                owner, ALICE_ID, expected_session_id="one",
                expected_incarnation_id="one-epoch", expected_link_id=link.link_id,
            )
    finally:
        event.remove(engine, "before_cursor_execute", fail_cleanup)

    assert enrollment.get((ALICE_ID, ALICE_ID, None)) == link
    with factory() as db:
        assert db.get(TelegramEnrollment, pending.id) is not None
