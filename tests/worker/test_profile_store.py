import json

import pytest
from fakes import make_profile

from pmworker.profile_store import ProfileDamaged, ProfileStore


def test_load_without_file_is_none(tmp_path):
    assert ProfileStore(tmp_path / "profile.json").load() is None


def test_profile_store_roundtrip_and_lookup_mismatch(tmp_path):
    path = tmp_path / "profile.json"
    store = ProfileStore(path)
    profile = make_profile()
    store.save(profile)
    assert store.load() == profile
    assert ProfileStore(path).load() == profile  # a new instance reads the same file
    assert store.lookup("kunde-1") == profile
    with pytest.raises(KeyError):
        store.lookup("kunde-2")


def test_lookup_without_profile_raises_key_error(tmp_path):
    with pytest.raises(KeyError):
        ProfileStore(tmp_path / "profile.json").lookup("kunde-1")


def test_save_replaces_profile_and_leaves_no_temp_file(tmp_path):
    store = ProfileStore(tmp_path / "profile.json")
    store.save(make_profile())
    store.save(make_profile().__class__(**{**make_profile().__dict__, "name": "Kunde Ä GmbH"}))
    assert store.load().name == "Kunde Ä GmbH"
    assert [p.name for p in tmp_path.iterdir()] == ["profile.json"]


def test_file_is_plain_utf8_json_without_ascii_escapes(tmp_path):
    path = tmp_path / "profile.json"
    ProfileStore(path).save(make_profile().__class__(**{**make_profile().__dict__, "name": "Müller & Söhne"}))
    text = path.read_bytes().decode("utf-8")
    assert "Müller & Söhne" in text and json.loads(text)["customer_id"] == "kunde-1"


def test_save_creates_missing_parent_directory(tmp_path):
    store = ProfileStore(tmp_path / "data" / "profile.json")
    store.save(make_profile())
    assert store.load() == make_profile()


def test_save_calls_are_serialized(tmp_path, monkeypatch):
    """write_private uses one fixed temp name, so concurrent saves (PUT /v1/profile) must not overlap."""
    import threading
    import time

    from pmworker import profile_store

    active = 0
    overlaps = 0
    guard = threading.Lock()

    def slow_write(path, data):
        nonlocal active, overlaps
        with guard:
            active += 1
            overlaps += active > 1
        time.sleep(0.05)
        path.write_bytes(data)
        with guard:
            active -= 1

    monkeypatch.setattr(profile_store, "write_private", slow_write)
    store = ProfileStore(tmp_path / "profile.json")
    threads = [threading.Thread(target=store.save, args=(make_profile(),)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps == 0
    assert store.load() == make_profile()


@pytest.mark.parametrize(
    "content",
    [b"not json {", b'{"customer_id": "kunde-1"}', b"[1, 2]", b'"S3cr3t-X"', b"\xff\xfe\x00", b'{"failure_policy": "S3cr3t-X"}'],
    ids=["syntax", "missing-fields", "list", "str", "bad-utf8", "bad-enum"],
)
def test_damaged_file_raises_profile_damaged_without_content(tmp_path, content):
    path = tmp_path / "profile.json"
    path.write_bytes(content)
    with pytest.raises(ProfileDamaged) as e:
        ProfileStore(path).load()
    assert str(e.value) == "Kundenprofil beschädigt – bitte neu speichern."
    assert "S3cr3t-X" not in str(e.value) and e.value.__cause__ is None
    with pytest.raises(ProfileDamaged):
        ProfileStore(path).lookup("kunde-1")


def test_damaged_file_can_be_overwritten_by_save(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("kaputt", encoding="utf-8")
    store = ProfileStore(path)
    store.save(make_profile())
    assert store.load() == make_profile()
