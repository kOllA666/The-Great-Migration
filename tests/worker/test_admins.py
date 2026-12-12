import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeClock

from pmworker.admins import (
    CONSOLE,
    CONSOLE_CODE_TTL,
    INVITE_TTL_DEFAULT,
    INVITE_TTL_MAX,
    AdminIdentity,
    AdminRegistry,
    EnrollmentError,
    EnrollmentLocked,
)

CODE_RE = r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}"
BAD_CODE = "AAAA-AAAA-AAAA"


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 12, 11, 10, 0, tzinfo=UTC))


@pytest.fixture
def registry(tmp_path, clock):
    reg = AdminRegistry(tmp_path / "admins.sqlite", clock)
    yield reg
    reg.close()


def _enroll(registry, name="Mae"):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    return registry.redeem(code, name)


def _fail(registry, times):
    for _ in range(times):
        with pytest.raises(EnrollmentError):
            registry.redeem(BAD_CODE, "x")


def test_constants():
    assert CONSOLE == "Konsole"
    assert CONSOLE_CODE_TTL == timedelta(minutes=15)
    assert INVITE_TTL_DEFAULT == timedelta(minutes=60)
    assert INVITE_TTL_MAX == timedelta(hours=24)


def test_console_code_enrolls_first_admin(registry, clock):
    code, expires = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    assert re.fullmatch(CODE_RE, code)
    assert expires == clock.now() + CONSOLE_CODE_TTL
    ident, token = registry.redeem(code, "Mae")
    assert isinstance(ident, AdminIdentity) and ident.name == "Mae"
    assert token.startswith("pmw_") and registry.authenticate(token) == ident
    info = registry.list_admins()[0]
    assert info.created_by == CONSOLE
    assert info.admin_id == ident.admin_id and info.revoked_at is None
    assert info.created_at == clock.now()


def test_admin_id_and_tokens_are_random(registry):
    ident1, token1 = _enroll(registry, "Mae")
    ident2, token2 = _enroll(registry, "Kim")
    assert ident1.admin_id != ident2.admin_id and token1 != token2
    assert re.fullmatch(r"[0-9a-f]{16}", ident1.admin_id)


def test_codes_are_unique_and_varied(registry):
    codes = {registry.create_code(CONSOLE, CONSOLE_CODE_TTL)[0] for _ in range(50)}
    assert len(codes) == 50


def test_ttl_bounds(registry):
    for bad in (timedelta(0), timedelta(seconds=-1), INVITE_TTL_MAX + timedelta(seconds=1)):
        with pytest.raises(ValueError):
            registry.create_code(CONSOLE, bad)
    registry.create_code(CONSOLE, INVITE_TTL_MAX)  # upper bound itself is allowed


def test_invite_records_inviting_admin(registry):
    ident, _ = _enroll(registry, "Mae")
    code, _ = registry.create_code(ident.admin_id, INVITE_TTL_DEFAULT)
    kim, _ = registry.redeem(code, "Kim")
    by_id = {a.admin_id: a for a in registry.list_admins()}
    assert by_id[kim.admin_id].created_by == ident.admin_id


def test_invitation_of_a_revoked_admin_is_no_longer_redeemable(registry):
    kim, _ = _enroll(registry, "Kim")
    code, _ = registry.create_code("Kim", INVITE_TTL_DEFAULT, creator_id=kim.admin_id)
    registry.revoke(kim.admin_id)
    with pytest.raises(EnrollmentError, match="Freischaltcode ungültig, abgelaufen oder schon benutzt."):
        registry.redeem(code, "Jo")
    assert [a.name for a in registry.list_admins()] == ["Kim"]


def test_invitation_written_after_its_creator_was_revoked_is_not_redeemable(registry):
    # Race: the invite request authenticated just before the revoke, its INSERT lands after the burn.
    kim, _ = _enroll(registry, "Kim")
    registry.revoke(kim.admin_id)
    late, _ = registry.create_code("Kim", INVITE_TTL_DEFAULT, creator_id=kim.admin_id)
    with pytest.raises(EnrollmentError, match="Freischaltcode ungültig, abgelaufen oder schon benutzt."):
        registry.redeem(late, "Jo")
    assert [a.name for a in registry.list_admins()] == ["Kim"]


def test_revoke_leaves_console_codes_and_codes_of_other_admins_alone(registry):
    kim, _ = _enroll(registry, "Kim")
    mae, _ = _enroll(registry, "Mae")
    kims, _ = registry.create_code("Kim", INVITE_TTL_DEFAULT, creator_id=kim.admin_id)
    kims_second, _ = registry.create_code("Kim", INVITE_TTL_DEFAULT, creator_id=kim.admin_id)
    maes, _ = registry.create_code("Mae", INVITE_TTL_DEFAULT, creator_id=mae.admin_id)
    console, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    registry.revoke(kim.admin_id)
    for code in (kims, kims_second):
        with pytest.raises(EnrollmentError):
            registry.redeem(code, "X")
    assert registry.redeem(maes, "Jo")[0].name == "Jo"
    assert registry.redeem(console, "Lou")[0].name == "Lou"


def test_revoke_does_not_touch_an_admin_who_joined_with_a_code_before(registry):
    kim, _ = _enroll(registry, "Kim")
    code, _ = registry.create_code("Kim", INVITE_TTL_DEFAULT, creator_id=kim.admin_id)
    jo, jo_token = registry.redeem(code, "Jo")  # Jo joined before Kim was revoked
    registry.revoke(kim.admin_id)
    assert registry.authenticate(jo_token) == jo
    assert {a.name: a.revoked_at is not None for a in registry.list_admins()} == {"Kim": True, "Jo": False}


def test_repeated_revoke_still_works_and_burns_nothing_new(registry):
    kim, _ = _enroll(registry, "Kim")
    registry.revoke(kim.admin_id)
    registry.revoke(kim.admin_id)
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    assert registry.redeem(code, "Mae")[0].name == "Mae"


def test_code_is_single_use(registry):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    registry.redeem(code, "Mae")
    with pytest.raises(EnrollmentError):
        registry.redeem(code, "Kim")
    assert [a.name for a in registry.list_admins()] == ["Mae"]


def test_expired_code_refused(registry, clock):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    clock.advance(timedelta(minutes=16))
    with pytest.raises(EnrollmentError):
        registry.redeem(code, "Mae")
    assert not registry.has_admins()


def test_code_valid_until_exactly_before_expiry(registry, clock):
    code, expires = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    clock.advance(CONSOLE_CODE_TTL - timedelta(seconds=1))
    assert clock.now() < expires
    registry.redeem(code, "Mae")


def test_code_invalid_at_exact_expiry(registry, clock):
    code, expires = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    clock.advance(CONSOLE_CODE_TTL)
    assert clock.now() == expires
    with pytest.raises(EnrollmentError):
        registry.redeem(code, "Mae")


def test_code_input_is_normalized(registry):
    variants = [
        lambda c: c.lower(),
        lambda c: c.replace("-", ""),
        lambda c: f"  {c.replace('-', ' ')}  ",
    ]
    for i, variant in enumerate(variants):
        code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
        ident, _ = registry.redeem(variant(code), f"Admin{i}")
        assert ident.name == f"Admin{i}"


@pytest.mark.parametrize("spelled", ["IIII-IIII-IIII", "llll llll llll", "iLiL-1I1l-Il1i"])
def test_ambiguous_characters_are_mapped(tmp_path, clock, monkeypatch, spelled):
    import pmworker.admins as admins

    monkeypatch.setattr(admins.secrets, "choice", lambda alphabet: alphabet[1])  # always "1"
    reg = AdminRegistry(tmp_path / "amb.sqlite", clock)
    try:
        code, _ = reg.create_code(CONSOLE, CONSOLE_CODE_TTL)
        assert code == "1111-1111-1111"
        reg.redeem(spelled, "Mae")
    finally:
        reg.close()


def test_zero_is_mapped_from_letter_o(tmp_path, clock, monkeypatch):
    import pmworker.admins as admins

    monkeypatch.setattr(admins.secrets, "choice", lambda alphabet: alphabet[0])  # always "0"
    reg = AdminRegistry(tmp_path / "zero.sqlite", clock)
    try:
        code, _ = reg.create_code(CONSOLE, CONSOLE_CODE_TTL)
        assert code == "0000-0000-0000"
        reg.redeem("OOOO-oooo-OoOo", "Mae")
    finally:
        reg.close()


def test_surrogate_code_is_a_failure_not_a_crash(registry):
    with pytest.raises(EnrollmentError):
        registry.redeem("\ud800", "x")


def test_wrong_codes_lock_out_after_five(registry, clock):
    _fail(registry, 5)
    good, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentLocked):
        registry.redeem(good, "Mae")
    clock.advance(timedelta(minutes=10, seconds=1))
    registry.redeem(good, "Mae")


def test_four_failures_do_not_lock(registry):
    _fail(registry, 4)
    _enroll(registry)


def test_lockout_is_not_extended_by_attempts_while_locked(registry, clock):
    _fail(registry, 5)
    clock.advance(timedelta(minutes=5))
    for _ in range(3):
        with pytest.raises(EnrollmentLocked):
            registry.redeem(BAD_CODE, "x")
    clock.advance(timedelta(minutes=5, seconds=1))  # 10 min 1 s after the 5th failure
    _enroll(registry)


def test_lockout_end_is_exact(registry, clock):
    _fail(registry, 5)
    clock.advance(timedelta(minutes=10) - timedelta(seconds=1))
    with pytest.raises(EnrollmentLocked):
        registry.redeem(BAD_CODE, "x")
    clock.advance(timedelta(seconds=1))
    _enroll(registry)


def test_lockout_lasts_full_ten_minutes_after_fifth_failure_even_if_spread(registry, clock):
    _fail(registry, 1)  # t=0
    clock.advance(timedelta(minutes=1))
    _fail(registry, 3)  # t=1
    clock.advance(timedelta(minutes=8))
    _fail(registry, 1)  # t=9, the 5th failure inside the window
    clock.advance(timedelta(minutes=9, seconds=59))  # 5th + 9:59 (the t=0 failure has aged out)
    with pytest.raises(EnrollmentLocked):
        registry.redeem(BAD_CODE, "x")
    clock.advance(timedelta(seconds=1))  # 5th + 10:00
    _enroll(registry)


def test_old_failures_age_out(registry, clock):
    _fail(registry, 4)
    clock.advance(timedelta(minutes=11))
    _fail(registry, 4)  # 4 old ones no longer count, so 4 new ones do not lock either
    _enroll(registry)


def test_failures_within_window_accumulate(registry, clock):
    _fail(registry, 3)
    clock.advance(timedelta(minutes=9))
    _fail(registry, 2)
    with pytest.raises(EnrollmentLocked):
        registry.redeem(BAD_CODE, "x")


def test_used_and_expired_codes_count_as_failures(registry, clock):
    used, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    registry.redeem(used, "Mae")
    expired, _ = registry.create_code(CONSOLE, timedelta(minutes=1))
    clock.advance(timedelta(minutes=2))
    for code in (used, expired, used, expired, used):
        with pytest.raises(EnrollmentError):
            registry.redeem(code, "Kim")
    with pytest.raises(EnrollmentLocked):
        registry.redeem(used, "Kim")


def test_name_errors_do_not_count_as_failures(registry):
    _enroll(registry, "Mae")
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    for _ in range(4):
        with pytest.raises(EnrollmentError):
            registry.redeem(code, "mae")  # taken
        with pytest.raises(EnrollmentError):
            registry.redeem(code, "")  # invalid format
    registry.redeem(code, "Kim")  # neither locked nor consumed


@pytest.mark.parametrize("name", ["Konsole", "KONSOLE", "konsole", "  Konsole  ", "KoNsOlE"])
def test_reserved_name_is_refused_before_the_code_and_not_counted(registry, name):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    for _ in range(6):  # more than MAX_FAILURES: a counted refusal would lock the registry
        with pytest.raises(EnrollmentError, match="^Dieser Name ist reserviert.$"):
            registry.redeem(code, name)
    with pytest.raises(EnrollmentError, match="^Dieser Name ist reserviert.$"):
        registry.redeem(BAD_CODE, name)  # a wrong code does not turn it into a code failure either
    assert registry.redeem(code, "Mae")[0].name == "Mae"  # the code was never consumed, no lockout


def test_reserved_name_is_not_a_failure_even_with_four_prior_failures(registry):
    _fail(registry, 4)
    with pytest.raises(EnrollmentError, match="reserviert"):
        registry.redeem(BAD_CODE, "Konsole")
    with pytest.raises(EnrollmentError):  # the fifth real failure locks: the reserved name added none
        registry.redeem(BAD_CODE, "x")
    with pytest.raises(EnrollmentLocked):
        registry.redeem(BAD_CODE, "x")


def test_lock_is_global_not_per_code(registry):
    _fail(registry, 5)
    with pytest.raises(EnrollmentLocked):
        registry.redeem("BBBB-BBBB-BBBB", "x")


def test_taken_name_refused_without_consuming_code(registry):
    _enroll(registry, "Mae")
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentError, match="vergeben"):
        registry.redeem(code, "mae")
    ident, _ = registry.redeem(code, "Kim")
    assert ident.name == "Kim"


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "a\nb", "a\x00b", "a\tb", "a​b"])
def test_invalid_names_refused(registry, name):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentError):
        registry.redeem(code, name)
    registry.redeem(code, "Mae")  # code was not consumed


def test_name_is_trimmed_and_length_limits(registry):
    ident, _ = _enroll(registry, "  Mae  ")
    assert ident.name == "Mae"
    ident, _ = _enroll(registry, "k")
    ident, _ = _enroll(registry, "x" * 64)
    assert len(ident.name) == 64


def test_name_uniqueness_uses_casefold(registry):
    _enroll(registry, "Straße")
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentError, match="vergeben"):
        registry.redeem(code, "STRASSE")


def test_revoked_token_rejected_immediately(registry):
    ident, token = _enroll(registry)
    assert registry.authenticate(token) == ident
    registry.revoke(ident.admin_id)
    assert registry.authenticate(token) is None
    info = registry.list_admins()[0]
    assert info.revoked_at is not None


def test_revoke_is_idempotent_and_keeps_first_timestamp(registry, clock):
    ident, _ = _enroll(registry)
    registry.revoke(ident.admin_id)
    first = registry.list_admins()[0].revoked_at
    clock.advance(timedelta(minutes=5))
    registry.revoke(ident.admin_id)
    assert registry.list_admins()[0].revoked_at == first


def test_revoke_unknown_id_raises_keyerror(registry):
    with pytest.raises(KeyError):
        registry.revoke("doesnotexist")


def test_revoked_name_stays_taken(registry):
    ident, _ = _enroll(registry, "Mae")
    registry.revoke(ident.admin_id)
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentError, match="vergeben"):
        registry.redeem(code, "Mae")


def test_has_admins_counts_only_active(registry):
    assert not registry.has_admins()
    ident, _ = _enroll(registry)
    assert registry.has_admins()
    registry.revoke(ident.admin_id)
    assert not registry.has_admins()


def test_list_admins_in_creation_order(registry, clock):
    _enroll(registry, "Mae")
    clock.advance(timedelta(seconds=1))
    _enroll(registry, "Kim")
    assert [a.name for a in registry.list_admins()] == ["Mae", "Kim"]


def test_authenticate_never_raises_on_bad_input(registry):
    _enroll(registry)
    mon = registry.set_monitoring_token()
    bad_inputs = ("", " ", "pmw_", "pmw_nope", "garbage", "pmw_" + "A" * 500, "\x00", "pmw_ä")
    for bad in (*bad_inputs, "pmw_\ud800", mon):
        assert registry.authenticate(bad) is None
    assert registry.authenticate(None) is None  # type: ignore[arg-type]


def test_nothing_secret_on_disk(registry, tmp_path):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    _, token = registry.redeem(code, "Mae")
    mon = registry.set_monitoring_token()
    # Also an unused code must not be stored in plain text.
    pending, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    blob = b"".join(p.read_bytes() for p in tmp_path.glob("admins.sqlite*"))
    assert blob  # we really looked at something
    for secret in (token, mon, code, code.replace("-", ""), pending, pending.replace("-", "")):
        assert secret.encode() not in blob
    # Even the random part of the tokens must not appear.
    assert token[4:].encode() not in blob and mon[4:].encode() not in blob


def test_data_survives_reopen(tmp_path, clock):
    path = tmp_path / "admins.sqlite"
    reg = AdminRegistry(path, clock)
    ident, token = _enroll(reg)
    mon = reg.set_monitoring_token()
    reg.close()
    reg = AdminRegistry(path, clock)
    try:
        assert reg.authenticate(token) == ident
        assert reg.check_monitoring_token(mon)
    finally:
        reg.close()


def test_monitoring_token_replaces_previous_and_is_not_an_admin_token(registry):
    _, admin_token = _enroll(registry)
    first = registry.set_monitoring_token()
    assert first.startswith("pmm_")
    assert registry.check_monitoring_token(first)
    second = registry.set_monitoring_token()
    assert second != first and second.startswith("pmm_")
    assert not registry.check_monitoring_token(first)
    assert registry.check_monitoring_token(second)
    assert registry.authenticate(second) is None
    assert not registry.check_monitoring_token(admin_token)


def test_monitoring_token_unset_rejects_everything(registry):
    for bad in ("", "pmm_", "pmm_x", "pmm_\ud800", "garbage"):
        assert not registry.check_monitoring_token(bad)
    assert not registry.check_monitoring_token(None)  # type: ignore[arg-type]


def test_error_message_is_the_same_for_unknown_used_expired(registry, clock):
    used, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    registry.redeem(used, "Mae")
    expired, _ = registry.create_code(CONSOLE, timedelta(minutes=1))
    clock.advance(timedelta(minutes=2))
    messages = set()
    for code in (BAD_CODE, used, expired):
        with pytest.raises(EnrollmentError) as exc:
            registry.redeem(code, "Kim")
        messages.add(str(exc.value))
    assert messages == {"Freischaltcode ungültig, abgelaufen oder schon benutzt."}


def test_exception_messages_do_not_leak_secrets(registry):
    code, _ = registry.create_code(CONSOLE, CONSOLE_CODE_TTL)
    with pytest.raises(EnrollmentError) as exc:
        registry.redeem("ZZZZ-ZZZZ-ZZZZ", "x")
    assert "ZZZZ" not in str(exc.value)
    _enroll(registry, "Mae")
    with pytest.raises(EnrollmentError) as exc:
        registry.redeem(code, "mae")
    assert code not in str(exc.value) and code.replace("-", "") not in str(exc.value)


def test_unknown_schema_version_refused_and_connection_closed(tmp_path, clock):
    path = tmp_path / "admins.sqlite"
    AdminRegistry(path, clock).close()
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("UPDATE schema_version SET version = 99")
    conn.close()
    with pytest.raises(RuntimeError, match="Schema-Version"):
        AdminRegistry(path, clock)
    path.unlink()  # would fail on Windows if the failed init had leaked its connection
