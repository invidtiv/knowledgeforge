from concurrent.futures import ThreadPoolExecutor

from knowledgeforge.core.memory_registry import MemoryRegistry
from knowledgeforge.core.models import MemoryCard


def test_concurrent_registry_reads_and_writes_share_one_connection(tmp_path):
    registry = MemoryRegistry(str(tmp_path / "registry.sqlite3"))
    projects = [f"project-{i}" for i in range(8)]
    for project in projects:
        registry.upsert_card(MemoryCard(type="decision", title=project, body="shared", project=project))

    def exercise(i):
        project = projects[i % len(projects)]
        card = registry.upsert_card(
            MemoryCard(type="decision", title=project, body="shared", project=project)
        )
        assert registry.get_card(card.card_id).project == project
        assert registry.get_by_content_hash(card.content_hash()).card_id == card.card_id
        assert [row.card_id for row in registry.list_cards(project=project)] == [card.card_id]
        assert registry.count() == len(projects)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(exercise, range(256)))
