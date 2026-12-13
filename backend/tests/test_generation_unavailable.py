"""POST /generate when OpenAI can't serve it: the generation_unavailable code, the breaker
that pauses generation, and daily-cap slots given back after failed upstream calls.

Every OpenAI reply here is scripted by FakeOpenAI: no real API call is made.
"""

from collections.abc import Callable
from datetime import date

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.services.limits import DailyCap, GenerationBreaker
from tests.conftest import BODY, FakeOpenAI, make_plan

UNAVAILABLE = {"detail": "Generation temporarily unavailable", "code": "generation_unavailable"}
AI_UNAVAILABLE = {"detail": "AI service unavailable", "code": "ai_unavailable"}
COMPARE_BODY = {"items": [{"concept_id": "milk_whole", "quantity": 1}], "stores": ["Lidl", "Penny"]}

# The reply OpenAI sent on 2026-12-13 once the account had no credits left.
NO_CREDITS = {
    "message": "You have no credits remaining. Add credits to continue using the API.",
    "type": "insufficient_quota",
    "code": "credit_balance_exhausted",
}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def with_clock(client: TestClient, seconds: int = 600) -> Clock:
    """Swap the app's breaker for one on a clock the test moves."""
    clock = Clock()
    app = client.app
    app.state.generation_breaker = GenerationBreaker(seconds, clock=clock)  # type: ignore[attr-defined]
    return clock


# --- Which errors pause generation ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error"),
    [
        pytest.param(429, NO_CREDITS, id="no-credits"),
        pytest.param(429, {"message": "quota", "code": "insufficient_quota"}, id="old-quota-code"),
        pytest.param(401, {"message": "Incorrect API key provided: sk-xyz"}, id="key-rejected"),
        pytest.param(403, {"message": "Country not supported"}, id="forbidden"),
    ],
)
def test_errors_only_the_operator_can_fix_return_generation_unavailable(
    client: TestClient,
    fake_llm: FakeOpenAI,
    caplog: pytest.LogCaptureFixture,
    status: int,
    error: dict[str, str],
) -> None:
    fake_llm.queue_status(status, **error)

    response = client.post("/generate", json=BODY)

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert response.headers["Retry-After"] == "600"
    assert error["message"] not in response.text
    assert "pausing POST /generate for 600s" in caplog.text
    assert any(r.levelname == "ERROR" for r in caplog.records)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        pytest.param(429, {"message": "Rate limit reached", "type": "requests"}, id="rate-limit"),
        pytest.param(500, {"message": "upstream exploded"}, id="server-error"),
    ],
)
def test_passing_errors_stay_ai_unavailable_and_do_not_pause(
    client: TestClient, fake_llm: FakeOpenAI, status: int, error: dict[str, str]
) -> None:
    fake_llm.queue_status(status, **error)
    fake_llm.queue_plan(make_plan())

    first = client.post("/generate", json=BODY)
    second = client.post("/generate", json=BODY)

    assert (first.status_code, first.json()) == (503, AI_UNAVAILABLE)
    assert "Retry-After" not in first.headers
    assert second.status_code == 200
    assert fake_llm.calls == 2


# --- The breaker ----------------------------------------------------------------------


def test_paused_generation_answers_without_calling_openai(
    client: TestClient, fake_llm: FakeOpenAI
) -> None:
    clock = with_clock(client)
    fake_llm.queue_status(429, **NO_CREDITS)
    assert client.post("/generate", json=BODY).status_code == 503

    clock.now += 100
    response = client.post("/generate", json=BODY)  # an extra OpenAI call would fail the test

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert response.headers["Retry-After"] == "500"
    assert fake_llm.calls == 1


def test_generation_resumes_once_the_pause_is_over(
    client: TestClient, fake_llm: FakeOpenAI
) -> None:
    clock = with_clock(client)
    fake_llm.queue_status(429, **NO_CREDITS)
    fake_llm.queue_plan(make_plan())
    assert client.post("/generate", json=BODY).status_code == 503

    clock.now += 600

    assert client.post("/generate", json=BODY).status_code == 200
    assert fake_llm.calls == 2


def test_paused_generation_does_not_use_the_daily_cap(
    make_client: Callable[..., TestClient], fake_llm: FakeOpenAI
) -> None:
    client = make_client(daily_generate_cap=1)
    clock = with_clock(client)
    fake_llm.queue_status(429, **NO_CREDITS)
    fake_llm.queue_plan(make_plan())

    statuses = [client.post("/generate", json=BODY).status_code for _ in range(5)]
    clock.now += 600
    statuses.append(client.post("/generate", json=BODY).status_code)

    assert statuses == [503] * 5 + [200]  # the one slot is still free after the pause


def test_invalid_requests_are_still_rejected_while_paused(
    client: TestClient, fake_llm: FakeOpenAI
) -> None:
    fake_llm.queue_status(429, **NO_CREDITS)
    client.post("/generate", json=BODY)

    response = client.post("/generate", json={**BODY, "supermarkets": ["Lidl", "Spar"]})

    assert response.json()["code"] == "unknown_store"


def test_compare_and_catalog_work_while_generation_is_paused(
    client: TestClient, fake_llm: FakeOpenAI
) -> None:
    fake_llm.queue_status(429, **NO_CREDITS)
    assert client.post("/generate", json=BODY).status_code == 503

    assert client.post("/compare", json=COMPARE_BODY).status_code == 200
    assert client.get("/api/catalog/meta").status_code == 200
    assert client.get("/api/catalog/concepts").status_code == 200
    assert fake_llm.calls == 1


def test_health_reports_paused_generation_and_stays_healthy(
    client: TestClient, fake_llm: FakeOpenAI
) -> None:
    clock = with_clock(client)
    fake_llm.queue_status(429, **NO_CREDITS)
    client.post("/generate", json=BODY)

    paused = client.get("/health")
    clock.now += 600
    resumed = client.get("/health").json()

    assert paused.status_code == 200
    assert paused.json()["status"] == "healthy"
    assert paused.json()["generation"] == "unavailable"
    assert resumed["generation"] == "available"


def test_zero_seconds_turns_the_pause_off(
    make_client: Callable[..., TestClient], fake_llm: FakeOpenAI
) -> None:
    client = make_client(generation_breaker_seconds=0)
    fake_llm.queue_status(429, **NO_CREDITS)
    fake_llm.queue_status(429, **NO_CREDITS)

    responses = [client.post("/generate", json=BODY) for _ in range(2)]

    assert [r.json() for r in responses] == [UNAVAILABLE, UNAVAILABLE]
    assert all("Retry-After" not in r.headers for r in responses)
    assert fake_llm.calls == 2  # OpenAI asked every time
    assert client.get("/health").json()["generation"] == "available"


def test_pause_length_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None, openai_api_key="sk-test").generation_breaker_seconds == 600

    monkeypatch.setenv("GENERATION_BREAKER_SECONDS", "90")

    assert Settings(_env_file=None, openai_api_key="sk-test").generation_breaker_seconds == 90


def test_breaker_unit() -> None:
    clock = Clock()
    breaker = GenerationBreaker(10, clock=clock)
    assert (breaker.is_open, breaker.retry_after()) == (False, 0)

    breaker.trip()
    clock.now += 0.5
    assert (breaker.is_open, breaker.retry_after()) == (True, 10)  # rounded up

    clock.now += 9.5
    assert (breaker.is_open, breaker.retry_after()) == (False, 0)

    off = GenerationBreaker(0, clock=clock)
    off.trip()
    assert off.is_open is False


# --- Daily-cap slots after failed upstream calls -------------------------------------
# A slot is given back only when OpenAI certainly didn't process (or bill) the call.


@pytest.mark.parametrize(
    "fail",
    [
        pytest.param(lambda f: f.queue_exception(httpx.ConnectError("refused")), id="connect"),
        pytest.param(
            lambda f: f.queue_exception(httpx2.ConnectError("refused")), id="connect-httpx2"
        ),
        pytest.param(lambda f: f.queue_status(401, "bad key"), id="401"),
        pytest.param(lambda f: f.queue_status(403, "forbidden"), id="403"),
        pytest.param(lambda f: f.queue_status(429, "slow down", type="requests"), id="429"),
        pytest.param(lambda f: f.queue_status(429, **NO_CREDITS), id="no-credits"),
        pytest.param(lambda f: f.queue_status(500, "upstream exploded"), id="500"),
        pytest.param(lambda f: f.queue_status(503, "overloaded"), id="503"),
    ],
)
def test_calls_openai_did_not_process_give_their_slot_back(
    make_client: Callable[..., TestClient],
    fake_llm: FakeOpenAI,
    fail: Callable[[FakeOpenAI], None],
) -> None:
    client = make_client(daily_generate_cap=1, generation_breaker_seconds=0)
    fail(fake_llm)
    fake_llm.queue_plan(make_plan())

    assert client.post("/generate", json=BODY).status_code == 503
    assert client.post("/generate", json=BODY).status_code == 200


@pytest.mark.parametrize(
    "fail",
    [
        # OpenAI may have finished, and billed, a call the client stopped waiting for.
        pytest.param(lambda f: f.queue_exception(httpx.ReadTimeout("slow")), id="sdk-timeout"),
        # The request may have been delivered before the connection broke.
        pytest.param(lambda f: f.queue_exception(httpx.ReadError("reset")), id="read-error"),
        pytest.param(lambda f: f.queue_status(400, "bad request"), id="400"),
    ],
)
def test_calls_openai_may_have_processed_keep_their_slot(
    make_client: Callable[..., TestClient],
    fake_llm: FakeOpenAI,
    fail: Callable[[FakeOpenAI], None],
) -> None:
    client = make_client(daily_generate_cap=1)
    fail(fake_llm)

    assert client.post("/generate", json=BODY).status_code in (502, 503, 504)
    assert client.post("/generate", json=BODY).json()["code"] == "daily_limit"


def test_request_deadline_keeps_the_slot(
    make_client: Callable[..., TestClient], fake_llm: FakeOpenAI
) -> None:
    client = make_client(daily_generate_cap=1, request_deadline_s=0.2)
    fake_llm.delay_s = 5
    fake_llm.queue_plan(make_plan())  # not consumed: the call is cancelled while waiting

    assert client.post("/generate", json=BODY).status_code == 504
    assert client.post("/generate", json=BODY).json()["code"] == "daily_limit"


def test_unusable_replies_keep_their_slot(
    make_client: Callable[..., TestClient], fake_llm: FakeOpenAI
) -> None:
    # OpenAI answered (and was paid) twice; only the content was unusable.
    client = make_client(daily_generate_cap=1)
    fake_llm.queue_raw("Sure! Milk, bread, eggs.")
    fake_llm.queue_raw("Still not JSON.")

    assert client.post("/generate", json=BODY).status_code == 502
    assert client.post("/generate", json=BODY).json()["code"] == "daily_limit"


def test_daily_cap_release_unit() -> None:
    today = [date(2026, 12, 14)]
    cap = DailyCap(1, today=lambda: today[0])

    cap.release()  # nothing taken: no-op, the cap stays 1
    assert [cap.try_acquire(), cap.try_acquire()] == [True, False]

    cap.release()
    assert cap.try_acquire() is True

    today[0] = date(2026, 12, 15)
    assert cap.try_acquire() is True
    today[0] = date(2026, 12, 16)
    cap.release()  # a slot from yesterday: gone with yesterday's count
    assert [cap.try_acquire(), cap.try_acquire()] == [True, False]
