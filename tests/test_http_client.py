import httpx
import pytest

from backend import config, http_client


@pytest.fixture
def fake_service():
    """Install a mock transport that replays the given status codes, and record sleeps."""
    calls, sleeps = [], []

    def install(statuses, headers=None):
        queue = list(statuses)

        def handler(request):
            calls.append(request)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return httpx.Response(item, headers=headers or {}, request=request)

        http_client.set_client(httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append)
        return calls, sleeps

    yield install
    http_client.set_client(None)


def test_success_needs_one_attempt(fake_service):
    calls, sleeps = fake_service([200])
    assert http_client.get("https://example.test/a", source="t").status_code == 200
    assert len(calls) == 1 and sleeps == []


def test_retries_5xx_with_exponential_backoff(fake_service):
    calls, sleeps = fake_service([503, 502, 200])
    assert http_client.get("https://example.test/a", source="t").status_code == 200
    assert len(calls) == 3
    assert sleeps == [config.HTTP_BACKOFF_BASE_SECONDS, 2 * config.HTTP_BACKOFF_BASE_SECONDS]


def test_gives_up_after_three_attempts_on_429(fake_service):
    calls, _ = fake_service([429, 429, 429, 200])
    assert http_client.get("https://example.test/a", source="t").status_code == 429
    assert len(calls) == config.HTTP_MAX_ATTEMPTS == 3


def test_retry_after_header_is_respected_but_capped(fake_service):
    _, sleeps = fake_service([429, 200], headers={"Retry-After": "120"})
    http_client.get("https://example.test/a", source="t")
    assert sleeps == [http_client.MAX_RETRY_AFTER_SECONDS]


def test_client_errors_are_not_retried(fake_service):
    calls, _ = fake_service([404])
    assert http_client.get("https://example.test/a", source="t").status_code == 404
    assert len(calls) == 1


def test_network_failure_raises_after_retries(fake_service):
    error = httpx.ConnectError("down")
    calls, _ = fake_service([error, error, error])
    with pytest.raises(http_client.ExternalServiceError) as excinfo:
        http_client.get("https://example.test/a", source="svc")
    assert excinfo.value.source == "svc"
    assert len(calls) == 3


def test_nominatim_user_agent_carries_contact_but_default_does_not():
    assert config.DEFAULT_USER_AGENT == "gridlens-solar-demo/0.1"
    if config.CONTACT_EMAIL:
        assert config.CONTACT_EMAIL in config.NOMINATIM_USER_AGENT
    assert "@" not in config.DEFAULT_USER_AGENT
