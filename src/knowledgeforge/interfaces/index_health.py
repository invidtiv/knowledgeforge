"""Periodic index health sampling for the REST service."""
from datetime import datetime, timezone
import logging

from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.ingest_queue import load_state

logger = logging.getLogger(__name__)
HEALTH_REFRESH_SECONDS = 60


def check_index_health(engine: KnowledgeForgeEngine) -> dict:
    checked_at = datetime.now(timezone.utc)
    parity = {}
    vectors = {}
    queue_last_success = None
    search_errors = None
    degraded = False
    try:
        parity = engine.get_index_parity()
        degraded = any(details["drift_fraction"] > 0.01 for details in parity.values())
        for collection, details in parity.items():
            vector_count = details["vector_count"]
            if vector_count is None:
                vectors[collection] = {"status": "keyword_only"}
            elif vector_count == 0:
                vectors[collection] = {"status": "empty"}
            else:
                try:
                    failures = engine.store.self_test(collection)
                    if failures:
                        vectors[collection] = {"status": "error", "failing_projects": failures}
                        degraded = True
                    else:
                        vectors[collection] = {"status": "ok"}
                except Exception as exc:
                    logger.warning("Vector self-test failed for %s (%s)", collection, type(exc).__name__)
                    vectors[collection] = {"status": "error", "error": type(exc).__name__}
                    degraded = True
    except Exception as exc:
        logger.warning("Index health check failed (%s)", type(exc).__name__)
        degraded = True

    try:
        state = load_state(engine.config, persist=False)
        last_success = max((item.get("last_success_at") or 0 for item in state["projects"]), default=0)
        if last_success:
            queue_last_success = datetime.fromtimestamp(last_success, tz=timezone.utc)
    except Exception as exc:
        logger.warning("Ingest health check failed (%s)", type(exc).__name__)

    if engine.query_log is not None:
        try:
            search_errors = engine.query_log.error_rate_last_hour(checked_at)
        except Exception as exc:
            logger.warning("Search telemetry health check failed (%s)", type(exc).__name__)

    return {
        "status": "degraded" if degraded else "ok",
        "checked_at": checked_at,
        "collection_parity": parity,
        "vector_self_test": vectors,
        "last_successful_ingest_at": queue_last_success,
        "search_errors_last_hour": search_errors,
    }
