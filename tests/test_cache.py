import pytest

from backend import cache


@pytest.fixture
def clock(tmp_path):
    now = [1_000.0]
    cache.configure(root=tmp_path, clock=lambda: now[0])
    yield now
    cache.configure()


def test_miss_then_hit(clock):
    assert cache.get("ns", "k", 60) is cache.MISS
    cache.set("ns", "k", {"a": 1})
    assert cache.get("ns", "k", 60) == {"a": 1}


def test_none_is_a_cacheable_value(clock):
    cache.set("ns", "empty", None)
    assert cache.get("ns", "empty", 60) is None


def test_ttl_expiry(clock):
    cache.set("ns", "k", "v")
    clock[0] += 59
    assert cache.get("ns", "k", 60) == "v"
    clock[0] += 1
    assert cache.get("ns", "k", 60) is cache.MISS


def test_short_expiry_overrides_long_ttl(clock):
    cache.set("ns", "k", "v", expires_in=10)
    clock[0] += 11
    assert cache.get("ns", "k", 3600) is cache.MISS


def test_none_ttl_means_forever(clock):
    cache.set("ns", "k", "v")
    clock[0] += 10**9
    assert cache.get("ns", "k", None) == "v"


def test_corrupt_file_is_a_miss(clock, tmp_path):
    cache.set("ns", "k", "v")
    next((tmp_path / "ns").glob("*.json")).write_text("{not json", encoding="utf-8")
    assert cache.get("ns", "k", 60) is cache.MISS


def test_concurrent_writes_to_one_key_do_not_fail(tmp_path):
    import threading

    cache.configure(root=tmp_path)
    errors = []

    def writer(n):
        try:
            for i in range(100):
                cache.set("ns", "same-key", {"writer": n, "i": i})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    cache.configure()
    assert errors == []
    assert not list((tmp_path / "ns").glob("*.tmp"))


def test_write_failure_is_swallowed(tmp_path, monkeypatch):
    cache.configure(root=tmp_path / "file-not-dir")
    (tmp_path / "file-not-dir").write_text("x")
    cache.set("ns", "k", "v")  # must not raise
    assert cache.get("ns", "k", 60) is cache.MISS
    cache.configure()


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("  Kızılay,   ANKARA ", "kızılay, ankara"),
        ("İZMİR", "izmir"),
        ("ISPARTA", "ısparta"),
        ("Iğdır", "ığdır"),
    ],
)
def test_normalize_text_key_uses_turkish_case_rules(raw, expected):
    assert cache.normalize_text_key(raw) == expected
