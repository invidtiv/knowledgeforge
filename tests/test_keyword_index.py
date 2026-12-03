from concurrent.futures import ThreadPoolExecutor

from knowledgeforge.core.keyword_index import KeywordIndex


def test_concurrent_searches_share_one_connection(tmp_path):
    index = KeywordIndex(str(tmp_path / "keyword.sqlite3"))
    collections = ("codebase", "memory_cards", "facts", "runbooks", "discoveries")
    expected = {}
    for collection in collections:
        ids = [f"{collection}:{number}" for number in range(120)]
        index.upsert_chunks(collection, ids, ["turn relay example"] * len(ids), [{}] * len(ids))
        expected[collection] = index.search("turn relay", collection)
        assert len(expected[collection]) == 24

    def search(number):
        collection = collections[number % len(collections)]
        return index.search("turn relay", collection) == expected[collection]

    with ThreadPoolExecutor(max_workers=12) as executor:
        assert all(executor.map(search, range(240)))
