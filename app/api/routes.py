from fastapi import APIRouter, Request

from app import __version__

health_router = APIRouter()
router = APIRouter()


@health_router.get("/health", include_in_schema=False)
def health() -> dict:
    return {
        "server_name": "governance-service",
        "ip_address": "unknown",
        "global_status": "Online",
        "groups": [
            {
                "group_name": "Service runtime",
                "group_status": "Operativo",
                "services": [{"name": "api", "status": "ok"}],
            }
        ],
    }


@router.get("/status", tags=["Service"])
def status(request: Request) -> dict:
    state = request.app.state
    enabled = state.qa_upstream is not None
    return {
        "service": "governance-service",
        "version": __version__,
        "stage": "governed-qa" if enabled else "bootstrap",
        "governance_enabled": enabled,
        # Which governed paths are wired, without origins or keys: a deploy check.
        "cases": {
            "qa": enabled,
            "rag": state.rag is not None,
            "recommender": state.recommender_upstream is not None,
            "review": state.review_cases is not None
            and state.authorize_supervisor is not None,
        },
    }
