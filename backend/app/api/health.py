from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import get_catalog, get_generation_breaker
from app.services.catalog import ProductCatalog
from app.services.limits import GenerationBreaker

router = APIRouter()


@router.get("/")
def root() -> dict[str, str]:
    return {"message": "ShopSmart AI API", "version": "1.0.0"}


@router.get("/health")
def health(
    catalog: Annotated[ProductCatalog, Depends(get_catalog)],
    breaker: Annotated[GenerationBreaker, Depends(get_generation_breaker)],
) -> dict[str, str]:
    # "healthy" even while generation is paused: the catalog and /compare still work.
    return {
        "status": "healthy",
        "catalog_version": catalog.catalog.version,
        "generation": "unavailable" if breaker.is_open else "available",
    }
