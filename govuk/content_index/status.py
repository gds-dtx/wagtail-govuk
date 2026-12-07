"""The content index's state, for the admin's Content catalogue › Index page.

Counted in the database: nothing here loads the indexed text.
"""

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count, Max
from django.utils import timezone

from govuk.models import (
    AdminJob,
    AISearchUsage,
    ContentEmbedding,
    HarvestedSource,
    IndexedChunk,
    IndexedDocument,
)

from .embeddings import get_embedder
from .indexer import INDEX_VERSION
from .jobs import LANE

FAILING_SHOWN = 20
RECENT_JOBS = 10


def waiting_for_embeddings(embedder) -> int:
    """Texts (by hash) with no vector from ``embedder``."""
    have = ContentEmbedding.objects.filter(model=embedder.key).values("text_hash")
    hashes = set()
    for model in (IndexedDocument, IndexedChunk):
        hashes.update(
            model.objects.exclude(embedding_hash="")
            .exclude(embedding_hash__in=have)
            .values_list("embedding_hash", flat=True)
            .distinct()
        )
    return len(hashes)


def _embeddings() -> dict:
    try:
        embedder = get_embedder()
    except ImproperlyConfigured as exc:
        return {"on": False, "label": str(exc)}
    if embedder is None:
        return {"on": False, "label": "Off (CONTENT_INDEX_EMBEDDINGS is not set)"}
    usage = AISearchUsage.objects.filter(day=timezone.now().date()).first()
    return {
        "on": True,
        "label": embedder.key,
        "waiting": waiting_for_embeddings(embedder),
        "vectors": ContentEmbedding.objects.filter(model=embedder.key).count(),
        "calls_today": usage.embedding_calls if usage else 0,
        "tokens_today": usage.embedding_tokens if usage else 0,
    }


def index_status() -> dict:
    documents = IndexedDocument.objects.all()
    by_kind = {
        (row["kind"], row["origin"]): row["count"]
        for row in documents.values("kind", "origin").annotate(count=Count("pk"))
    }
    kinds = [
        {
            "label": f"{dict(IndexedDocument.Kind.choices)[kind]}s"
            + (", published elsewhere" if origin == IndexedDocument.Origin.EXTERNAL else ""),
            "count": count,
        }
        for (kind, origin), count in sorted(by_kind.items(), key=lambda item: (item[0][0], item[0][1] != IndexedDocument.Origin.SITE))
    ]
    sources = HarvestedSource.objects.all()
    statuses = dict(sources.values_list("status").annotate(count=Count("pk")))
    failing = sources.filter(status__in=[HarvestedSource.Status.FAILED, HarvestedSource.Status.BLOCKED])
    return {
        "documents": {
            "total": sum(by_kind.values()),
            "kinds": kinds,
            "stale": documents.exclude(index_version=INDEX_VERSION).count(),
            "chunks": IndexedChunk.objects.count(),
            "last_indexed": documents.aggregate(last=Max("indexed_at"))["last"],
        },
        "embeddings": _embeddings(),
        "sources": {
            "total": sum(statuses.values()),
            "statuses": [
                {"label": label, "count": statuses[value]}
                for value, label in HarvestedSource.Status.choices
                if statuses.get(value)
            ],
            "last_fetched": sources.aggregate(last=Max("fetched_at"))["last"],
            "failing": list(failing.order_by("-failures", "url")[:FAILING_SHOWN]),
            "failing_total": failing.count(),
        },
        "jobs": list(AdminJob.objects.filter(lane=LANE).select_related("started_by")[:RECENT_JOBS]),
    }
