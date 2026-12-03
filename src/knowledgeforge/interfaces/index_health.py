"""Periodic index health sampling for the REST service."""
from datetime import datetime, timezone
import logging

from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.ingest_queue import read_last_chunk_ingest

logger = logging.getLogger(__name__)


def check_vector_health(engine: KnowledgeForgeEngine, parity: dict) -> dict:
    vectors = {}
    for collection, details in parity.items():
        count = details["vector_count"]
        if count is None:
            vectors[collection] = {"status": "keyword_only"}
        elif count == 0:
            vectors[collection] = {"status": "empty"}
        else:
            try:
                failures = engine.store.self_test(collection)
                vectors[collection] = (
                    {"status": "error", "failing_projects": failures} if failures else {"status": "ok"}
                )
            except Exception as exc:
                logger.warning("Vector self-test failed for %s (%s)", collection, type(exc).__name__)
                vectors[collection] = {"status": "error", "error": type(exc).__name__}
    return vectors


def check_index_health(engine: KnowledgeForgeEngine) -> dict:
    checked_at = datetime.now(timezone.utc)
    parity = {}
    last_chunk_ingest = None
    search_errors = None
    degraded = False
    try:
        parity = engine.get_index_parity()
        degraded = any(details["drift_fraction"] > 0.01 for details in parity.values())
    except Exception as exc:
        logger.warning("Index health check failed (%s)", type(exc).__name__)
        degraded = True

    try:
        last_success = read_last_chunk_ingest(engine.config)
        if last_success:
            last_chunk_ingest = datetime.fromtimestamp(last_success, tz=timezone.utc)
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
        "last_successful_ingest_at": last_chunk_ingest,
        "search_errors_last_hour": search_errors,
    }
