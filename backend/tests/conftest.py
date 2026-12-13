import asyncio
import json
import os
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

# Importing app.main builds the module-level app, which needs a key. Set a fake one so the
# developer's real key from backend/.env is never picked up (env vars win over .env).
os.environ["OPENAI_API_KEY"] = "sk-test-not-a-real-key"

from app.api.deps import get_llm_client  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.limits import limiter  # noqa: E402

ALLOWED_ORIGIN = "http://localhost:3000"
FIXTURE_CATALOG = Path(__file__).parent / "fixtures" / "catalog_small.json"
FAKE_BASE_URL = "https://openai.test/v1"
# catalog_at.csv as first collected: every row seen on 2026-10-15, no promotion. Tests of
# prices and dates use this copy; data_src/catalog_at.csv changes with every price scan.
FROZEN_CATALOG_AT = Path(__file__).parent / "fixtures" / "catalog_at.csv"
# concepts_at.csv naming the concepts of FROZEN_CATALOG_AT (data_src/concepts_at.csv follows
# the live CSV and drops concepts whose last product is gone). Build the frozen CSV with it.
FROZEN_CONCEPTS_AT = Path(__file__).parent / "fixtures" / "concepts_at.csv"

# A valid request against the fixture catalog: AT, 18 food candidates.
BODY: dict[str, Any] = {"supermarkets": ["Lidl", "Penny"], "budget": 50}

# AT fixture products used by the default plan.
MILK = "at-lidl-milk-1l"  # €1.29
APPLES = "at-lidl-apples-1kg"  # €1.99
RICE = "at-penny-rice-1kg"  # €2.29
SOAP = "at-lidl-dish-soap-500ml"  # €0.99, non-food
DEFAULT_LINES = {MILK: 2, APPLES: 2, RICE: 1}  # €8.85


def ing(product_id: str, amount: int) -> dict[str, Any]:
    """A menu ingredient: `amount` per person in g, ml or pcs (see the product's unit)."""
    return {"product_id": product_id, "amount_per_person": amount}


def meal(*ingredients: dict[str, Any], name: str = "Porridge") -> dict[str, Any]:
    return {"name": name, "description": "Quick and filling", "ingredients": list(ingredients)}


# Default day, per person: milk 200 ml, apples 450 g, rice 200 g = 1062 kcal.
def day(name: str, snack: bool = True) -> dict[str, Any]:
    return {
        "day": name,
        "breakfast": meal(ing(MILK, 200), ing(APPLES, 150)),
        "lunch": meal(ing(RICE, 100), name="Rice bowl"),
        "dinner": meal(ing(RICE, 100), ing(APPLES, 150), name="Rice with apples"),
        "snack": meal(ing(APPLES, 150), name="Apple") if snack else None,
    }


def make_plan(
    lines: dict[str, int] | None = None, days: int | None = None, **overrides: Any
) -> dict[str, Any]:
    """An LLM reply. Shopping mode: `lines` maps product id -> packs. Menu mode (`days`
    given): `days` default days, see `day`; `lines` is ignored."""
    plan: dict[str, Any]
    if days is not None:
        plan = {"menu": [day(f"Day {i + 1}") for i in range(days)], "notes": "Buy seasonal."}
    else:
        plan = {
            "lines": [{"product_id": i, "packs": n} for i, n in (lines or DEFAULT_LINES).items()],
            "notes": "Buy seasonal.",
        }
    return {**plan, **overrides}


def completion(
    content: str | None, *, refusal: str | None = None, finish_reason: str = "stop"
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class FakeOpenAI:
    """A real `AsyncOpenAI` whose HTTP transport is scripted: no network, real SDK parsing.

    Queue one reply per expected API call; an unexpected extra call fails the test.
    """

    def __init__(self) -> None:
        self._replies: list[httpx.Response | Exception] = []
        self.requests: list[dict[str, Any]] = []
        self.delay_s = 0.0  # simulated latency of every call
        self.client = AsyncOpenAI(
            api_key="sk-test-not-a-real-key",
            base_url=FAKE_BASE_URL,
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
        )

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        await asyncio.sleep(self.delay_s)
        if not self._replies:
            raise AssertionError("unexpected extra OpenAI call")
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def queue_plan(self, plan: dict[str, Any], times: int = 1) -> None:
        for _ in range(times):
            self.queue_completion(completion(json.dumps(plan)))

    def queue_completion(self, body: dict[str, Any]) -> None:
        self._replies.append(httpx.Response(200, json=body))

    def queue_raw(self, content: str | None, **kwargs: Any) -> None:
        self.queue_completion(completion(content, **kwargs))

    def queue_status(self, status: int, message: str = "error", **error: Any) -> None:
        """An error reply; `error` adds fields to its body, such as `type` and `code`."""
        body = {"error": {"message": message, **error}}
        self._replies.append(httpx.Response(status, json=body))

    def queue_exception(self, error: Exception) -> None:
        self._replies.append(error)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def messages(self, call: int = -1) -> list[dict[str, Any]]:
        return self.requests[call]["messages"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def guard(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("network access attempted in tests")

    monkeypatch.setattr(socket.socket, "connect", guard)


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    # The limiter is module-level (one per process), so clear its counters between tests.
    limiter.reset()


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "openai_api_key": "sk-test-not-a-real-key",
        "openai_model": "test-model",
        "openai_temperature": 0.1,
        "cors_origins": [ALLOWED_ORIGIN],
        "catalog_path": FIXTURE_CATALOG,
        # The small default plans are outside the real kcal range; kcal checks have their
        # own tests.
        "min_kcal_per_person_day": 0,
        "max_kcal_per_person_day": 100_000,
        # Most test budgets are "tight"; the candidate filter has its own tests.
        "tight_budget_per_person_day": 0,
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def fake_llm() -> FakeOpenAI:
    return FakeOpenAI()


@pytest.fixture
def make_client(fake_llm: FakeOpenAI) -> Callable[..., TestClient]:
    """Build a TestClient for an app with the given Settings overrides."""

    def build(**overrides: Any) -> TestClient:
        app = create_app(make_settings(**overrides))
        app.dependency_overrides[get_llm_client] = lambda: fake_llm.client
        return TestClient(app)

    return build


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()
