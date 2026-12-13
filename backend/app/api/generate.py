import logging
from typing import Annotated

import openai
from fastapi import APIRouter, Depends, Request
from openai import AsyncOpenAI

from app.api.deps import (
    get_catalog,
    get_daily_cap,
    get_generation_breaker,
    get_llm_client,
    get_settings,
)
from app.config import Settings
from app.errors import AppError
from app.schemas.requests import GenerateRequest
from app.schemas.responses import GenerateResponse
from app.services.catalog import ProductCatalog
from app.services.limits import DailyCap, GenerationBreaker, current_rate_limit, limiter
from app.services.llm import LLMOutputError
from app.services.planner import (
    NotEnoughProductsError,
    create_plan,
    select_candidates,
    to_response,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def needs_operator(error: openai.APIError) -> bool:
    """True for OpenAI errors that fail every request until the operator acts: no credits
    left (429 with type or code `insufficient_quota`), or the key rejected (401, 403).
    A plain 429 rate limit passes with time and stays `ai_unavailable`."""
    if isinstance(error, openai.AuthenticationError | openai.PermissionDeniedError):
        return True
    return isinstance(error, openai.RateLimitError) and "insufficient_quota" in (
        error.type,
        error.code,
    )


def not_processed(error: openai.APIError) -> bool:
    """True when OpenAI certainly did not process (or bill) the call, so its daily-cap slot
    can be given back: the connection was never made, or OpenAI refused the request with
    401, 403, 429 (rate limit or no credits) or a 5xx.

    Timeouts are not among them: OpenAI may have finished, and billed, a call the client
    stopped waiting for, and the daily cap is the bound on that cost.
    """
    if isinstance(error, openai.APITimeoutError):
        return False
    if isinstance(error, openai.APIConnectionError):
        # The SDK wraps the transport's error: httpx2 by default, httpx for a legacy
        # client. Both call a failure to connect (nothing sent yet) ConnectError; a
        # connection lost later may have delivered the request.
        return type(error.__cause__).__name__ == "ConnectError"
    if isinstance(error, openai.APIStatusError):
        return error.status_code in (401, 403, 429) or error.status_code >= 500
    return False


def generation_unavailable(breaker: GenerationBreaker) -> AppError:
    retry_after = breaker.retry_after()
    return AppError(
        503,
        "generation_unavailable",
        "Generation temporarily unavailable",
        headers={"Retry-After": str(retry_after)} if retry_after else None,
    )


@router.post("/generate", response_model=GenerateResponse)
@limiter.limit(current_rate_limit)
async def generate(
    request: Request,  # required by slowapi
    user_input: GenerateRequest,
    client: Annotated[AsyncOpenAI, Depends(get_llm_client)],
    settings: Annotated[Settings, Depends(get_settings)],
    daily_cap: Annotated[DailyCap, Depends(get_daily_cap)],
    catalog: Annotated[ProductCatalog, Depends(get_catalog)],
    breaker: Annotated[GenerationBreaker, Depends(get_generation_breaker)],
) -> GenerateResponse:
    # Request checks that need the catalog; before the daily cap so they don't use it up.
    known_stores = catalog.stores_by_country()[user_input.country]
    if unknown := [s for s in user_input.supermarkets if s not in known_stores]:
        logger.info("Unknown stores for %s: %s", user_input.country, unknown)
        raise AppError(422, "unknown_store", "Unknown store for the selected country")
    try:
        candidates = select_candidates(catalog, user_input)
    except NotEnoughProductsError as e:
        logger.info("Not enough products: %s", e)
        raise AppError(
            422, "not_enough_products", "Not enough products for these stores and diets"
        ) from None

    # While paused, answer at once: no OpenAI call, no daily-cap slot.
    if breaker.is_open:
        logger.info("Generation paused for another %ss, OpenAI not called", breaker.retry_after())
        raise generation_unavailable(breaker)

    # Checked after the per-IP limit, so throttled requests don't use up the daily budget.
    if not daily_cap.try_acquire():
        logger.warning("Daily /generate cap of %d reached", daily_cap.cap)
        raise AppError(503, "daily_limit", "Daily limit reached, try tomorrow")

    logger.info(
        "Mode: %s, Budget: €%s, Family: %s, Candidates: %d",
        user_input.mode,
        user_input.budget,
        user_input.family_size,
        len(candidates),
    )
    try:
        result = await create_plan(client, settings, catalog, user_input, candidates)
        return to_response(result, user_input, catalog, settings)
    # Timeouts keep their daily-cap slot: OpenAI may have processed and billed the call.
    except openai.APITimeoutError:
        logger.exception("OpenAI request timed out")
        raise AppError(504, "ai_timeout", "AI service timed out") from None
    except TimeoutError:
        logger.exception("Request deadline of %ss exceeded", settings.request_deadline_s)
        raise AppError(504, "ai_timeout", "AI service timed out") from None
    except openai.APIError as e:
        # A call OpenAI certainly didn't process gives its slot back, so an outage or an
        # empty credit balance never uses up the day's budget.
        if not_processed(e):
            daily_cap.release()
        if needs_operator(e):
            breaker.trip()
            # ERROR with its own text, for a log-based alert: nothing fixes this but the
            # operator (add credits, replace the key).
            logger.exception(
                "OpenAI refused the request until the operator acts (no credits or key "
                "rejected); pausing POST /generate for %ss",
                breaker.seconds,
            )
            raise generation_unavailable(breaker) from None
        logger.exception("OpenAI request failed")
        raise AppError(503, "ai_unavailable", "AI service unavailable") from None
    except LLMOutputError:
        logger.exception("LLM returned an unusable plan")
        raise AppError(502, "generation_failed", "Failed to generate plan") from None
    except Exception:
        logger.exception("Unexpected error while generating plan")
        raise AppError(500, "generation_failed", "Failed to generate plan") from None
