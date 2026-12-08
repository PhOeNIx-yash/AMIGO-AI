import os
import time
import datetime

import amigo.core.rag_engine as rag_engine
from amigo.core.rag_indexer import RAGIndexer


def test_cleanup_stale_memvid_temps(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_engine, "RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rag_engine, "MEMVID_PATH", str(tmp_path / "amigo_memory.mv2"))

    active = tmp_path / "amigo_memory.mv2"
    active.write_bytes(b"active")

    stale = tmp_path / ".amigo_memory.mv2.abc123"
    stale.write_bytes(b"stale")
    old_ts = time.time() - 600
    os.utime(stale, (old_ts, old_ts))

    fresh = tmp_path / ".amigo_memory.mv2.xyz789"
    fresh.write_bytes(b"fresh")

    removed = rag_engine.cleanup_stale_memvid_temps(max_age_seconds=300.0)
    assert removed == 1
    assert active.exists()
    assert not stale.exists()
    assert fresh.exists()


def test_episodic_memory_decay_ordering():
    now = datetime.datetime(2026, 11, 29, 12, 0, 0)
    recent_ts = now.isoformat()
    old_ts = (now - datetime.timedelta(days=120)).isoformat()

    w_corr = rag_engine._compute_memory_decay(old_ts, confidence=1.0, importance=1.0, source="correction", now=now)
    w_user = rag_engine._compute_memory_decay(old_ts, confidence=0.95, importance=1.0, source="user-stated", now=now)
    w_inf_old = rag_engine._compute_memory_decay(old_ts, confidence=0.70, importance=1.0, source="inferred", now=now)
    w_inf_new = rag_engine._compute_memory_decay(recent_ts, confidence=0.70, importance=1.0, source="inferred", now=now)

    assert w_corr > w_user > w_inf_old
    assert w_inf_new > w_inf_old


def test_profile_memory_crud_and_api(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_engine, "RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rag_engine, "MEMVID_PATH", str(tmp_path / "amigo_memory.mv2"))
    monkeypatch.setattr(rag_engine, "_mv_instance", None)
    monkeypatch.setattr(rag_engine, "_initialized", False)
    monkeypatch.setattr(rag_engine, "_profile_cache", None)
    rag_engine._invalidate_user_facts_cache()

    try:
        fid = rag_engine.add_user_fact("User likes dark mode", category="preference", importance=0.9)
        assert fid is not None and fid != "existing"

        updated = rag_engine.update_user_memory(fid, text="User strongly prefers dark mode", source="correction", confidence=1.0)
        assert updated is not None
        assert updated["text"] == "User strongly prefers dark mode"
        assert updated["source"] == "correction"

        new_fid = updated["id"]
        assert rag_engine.delete_user_memory(new_fid) is True
        assert rag_engine.delete_user_memory(new_fid) is False
    finally:
        rag_engine._reset_memvid()


def test_memvid_only_profile_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_engine, "RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rag_engine, "MEMVID_PATH", str(tmp_path / "amigo_memory.mv2"))
    monkeypatch.setattr(rag_engine, "_mv_instance", None)
    monkeypatch.setattr(rag_engine, "_initialized", False)
    monkeypatch.setattr(rag_engine, "_profile_cache", None)

    try:
        profile = rag_engine.load_profile()
        profile["identity"]["name"] = "Yash"
        profile["ui_settings"]["theme"] = "dark"
        rag_engine._persist_profile_sync(profile)

        # Clear in-memory cache and reload directly from Memvid
        monkeypatch.setattr(rag_engine, "_profile_cache", None)
        reloaded = rag_engine.load_profile()
        assert reloaded["identity"]["name"] == "Yash"
        assert reloaded["ui_settings"]["theme"] == "dark"
        assert not (tmp_path / "amigo_profile.json").exists()
    finally:
        rag_engine._reset_memvid()


def test_rag_indexer_watch_debounce(tmp_path, monkeypatch):
    import amigo.core.rag_indexer as rag_indexer_mod
    monkeypatch.setattr(rag_indexer_mod, "SKIP_DIRS", {"node_modules", ".git"})
    indexed = []
    removed = []

    class DummyRag:
        SUPPORTED_EXTENSIONS = {".pdf", ".md", ".txt"}

        def load_profile(self):
            return {}

        def index_document(self, path):
            indexed.append(path)
            return True

        def remove_document(self, path, commit_changes=True):
            removed.append(path)
            return 1

        def clear_search_cache(self):
            pass

    doc = tmp_path / "notes.md"
    doc.write_text("# Hello\nWorld", encoding="utf-8")
    ignored = tmp_path / "~$notes.docx"
    ignored.write_text("lock", encoding="utf-8")

    indexer = RAGIndexer(rag_engine=DummyRag())
    assert indexer._should_watch_path(str(doc)) is True
    assert indexer._should_watch_path(str(ignored)) is False

    indexer._enqueue_watch_event("upsert", str(doc), debounce_seconds=0.0)
    count = indexer._process_watch_queue_once()
    assert count == 1
    assert len(indexed) == 1

    doc.unlink()
    indexer._enqueue_watch_event("delete", str(doc), debounce_seconds=0.0)
    count2 = indexer._process_watch_queue_once()
    assert count2 == 1
    assert len(removed) == 1


def test_saved_memvid_memories_appear_in_profile_prompt_and_invalidate_cache(tmp_path, monkeypatch):
    import amigo.core.llm_agent as llm_agent

    monkeypatch.setattr(rag_engine, "RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rag_engine, "MEMVID_PATH", str(tmp_path / "amigo_memory.mv2"))
    monkeypatch.setattr(rag_engine, "_mv_instance", None)
    monkeypatch.setattr(rag_engine, "_initialized", False)
    monkeypatch.setattr(rag_engine, "_profile_cache", None)
    monkeypatch.setattr(llm_agent, "_profile_prompt_cache", None)
    monkeypatch.setattr(llm_agent, "_turn_context_cache", None)

    mem_records = []
    monkeypatch.setattr(rag_engine, "_get_user_facts_records", lambda: [dict(r) for r in mem_records])

    # Initially no memories
    rag_engine._invalidate_user_facts_cache()
    ctx_before = llm_agent.build_turn_runtime_context("What is my name?")
    assert "User Profile & Memory" not in ctx_before

    # Simulate adding a memory into Memvid user_facts and invalidating/bumping version
    mem_records.append({
        "id": "42",
        "text": "Name is Yash",
        "category": "user_memory",
        "importance": 1.0,
        "confidence": 0.95,
        "source": "user-stated",
        "timestamp": datetime.datetime.now().isoformat(),
    })
    rag_engine._bump_profile_version()

    prompt = rag_engine.get_user_profile_prompt("", semantic_search=False)
    assert "Saved user fact: Name is Yash" in prompt

    ctx_after = llm_agent.build_turn_runtime_context("What is my name?")
    assert "[User Profile & Memory]:" in ctx_after
    assert "Saved user fact: Name is Yash" in ctx_after
