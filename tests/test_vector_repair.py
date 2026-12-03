import hashlib

import pytest
from typer.testing import CliRunner

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core import store
from knowledgeforge.interfaces import cli
from knowledgeforge.maintenance.vector_repair import inspect_vectors


class FakeCollection:
    def __init__(self):
        self.documents = {"healthy": "intact vector", "missing": "original document"}
        self.metadata = {"healthy": {"project": "one"}, "missing": {"project": "two", "status": "active"}}
        self.embeddings = {"healthy": [1.0, 0.0]}
        self.upserts = []

    def get(self, *, ids, include):
        result = {"ids": ids}
        if "embeddings" in include:
            if "missing" in ids and "missing" not in self.embeddings:
                raise RuntimeError("Internal error: Error finding id")
            result["embeddings"] = [self.embeddings[key] for key in ids]
        if "documents" in include:
            result["documents"] = [self.documents[key] for key in ids]
        if "metadatas" in include:
            result["metadatas"] = [self.metadata[key] for key in ids]
        return result

    def upsert(self, **kwargs):
        self.upserts.append(kwargs)
        self.embeddings.update(zip(kwargs["ids"], kwargs["embeddings"], strict=True))


class FakeStore:
    def __init__(self, collection):
        self.collection = collection

    def collection_ids(self, name):
        return set(self.collection.documents) if name == "memory_cards" else set()

    def _get_collection(self, name):
        assert name == "memory_cards"
        return self.collection


def test_repair_bisects_missing_ids_and_upserts_whole_records():
    collection = FakeCollection()
    store = FakeStore(collection)

    class Embedder:
        def embed_batch(self, texts, batch_size):
            assert texts == ["original document"]
            return [[0.0, 1.0]]

    report = inspect_vectors(store, ["memory_cards", "facts"])
    entry, = report["memory_cards"]["missing"]
    assert entry == {
        "id": "missing", "project": "two",
        "text_sha256": hashlib.sha256(b"original document").hexdigest(),
    }
    assert report["facts"]["total"] == 0
    assert collection.upserts == []
    result = inspect_vectors(store, ["memory_cards"], apply=True, embedder=Embedder())
    assert result["memory_cards"]["repaired"] == 1
    assert collection.upserts == [{
        "ids": ["missing"], "documents": ["original document"],
        "metadatas": [collection.metadata["missing"]], "embeddings": [[0.0, 1.0]],
    }]
    assert not inspect_vectors(store, ["memory_cards"])["memory_cards"]["missing"]


def test_repair_does_not_treat_unrelated_failures_as_missing(monkeypatch):
    collection = FakeCollection()

    def fail(**kwargs):
        raise RuntimeError("I/O operation failed")

    monkeypatch.setattr(collection, "get", fail)
    with pytest.raises(RuntimeError, match="I/O operation failed"):
        inspect_vectors(FakeStore(collection), ["memory_cards"])
    assert collection.upserts == []


@pytest.mark.parametrize("command", ["check-vectors", "repair-vectors"])
def test_vector_commands_refuse_to_open_the_store_with_api_up(tmp_path, monkeypatch, command):
    data_dir = tmp_path / "unused"
    monkeypatch.setattr(KnowledgeForgeConfig, "load_config", lambda: KnowledgeForgeConfig(data_dir=str(data_dir)))
    monkeypatch.setattr(cli, "_api_listening", lambda _: True)

    def unexpected_open(*args, **kwargs):
        pytest.fail("The vector store must never be constructed while the API is reachable")

    monkeypatch.setattr(store, "VectorStore", unexpected_open)
    response = CliRunner().invoke(cli.app, ["index", command])
    assert response.exit_code == 1
    assert "Stop the KnowledgeForge API" in response.output
    assert not (data_dir / "chromadb" / "chroma.sqlite3").exists()
