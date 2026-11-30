"""Synthetic retrieval & context-size benchmark comparing three retrieval profiles (WP4).

Uses strictly synthetic records inside a temporary directory; never reads personal memory.
"""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
import tempfile
import time

from ai_memory.answering import GeminiAnswerProvider
from ai_memory.catalog import serialized_utf8_bytes
from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore
from ai_memory.worker import BackgroundWorker

REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_synthetic_vault(core: MemoryCore, owner) -> dict[str, str]:
    ctx_id = core.dispatch(client=owner, operation="open_context", payload={"purpose": "seed"})["data"]["context_id"]
    ses_id = core.dispatch(
        client=owner,
        operation="start_session",
        context_id=ctx_id,
        idempotency_key="bench-ses-1",
        payload={"source_application": "benchmark", "capture_coverage": "partial_events", "scope_id": "shared"},
    )["data"]["session_id"]

    # Seed 25 synthetic memories + 6 synthetic tasks + 1 synthetic synced Markdown document
    evts = [
        {"speaker": "user", "content": f"Synthetic benchmark fact {i}: service latency target is {100 + i}ms and uses SQLite WAL."}
        for i in range(25)
    ]
    evt_ids = core.dispatch(
        client=owner,
        operation="append_events",
        context_id=ctx_id,
        idempotency_key="bench-evts-1",
        payload={"session_id": ses_id, "events": evts},
    )["data"]["accepted_ids"]

    for i, eid in enumerate(evt_ids):
        mtype = "state" if i < 2 else ("decision" if i < 4 else "fact")
        core.dispatch(
            client=owner,
            operation="create_memory",
            context_id=ctx_id,
            idempotency_key=f"bench-mem-{i}",
            payload={
                "type": mtype,
                "scope_id": "shared",
                "title": f"Synthetic Architecture Note {i:02d}",
                "body": f"Synthetic benchmark fact {i}: service latency target is {100 + i}ms and uses SQLite WAL. " + ("Context detail. " * 20),
                "origin": "explicit_user_statement",
                "sources": [{"record_id": eid}],
            },
        )

    for i in range(6):
        core.dispatch(
            client=owner,
            operation="create_task",
            context_id=ctx_id,
            idempotency_key=f"bench-task-{i}",
            payload={
                "scope_id": "shared",
                "title": f"Synthetic Sprint Task {i:02d}",
                "body": f"Complete synthetic milestone {i} for retrieval evaluation.",
                "status": "next" if i >= 2 else "in_progress",
                "priority": "high" if i == 0 else "normal",
                "origin": "explicit_user_statement",
                "sources": [{"record_id": evt_ids[0]}],
            },
        )

    md_bytes = (
        "# Synthetic Runbook\n\n"
        "Primary latency target is 100ms using SQLite WAL and FTS5 lexical search.\n"
        "Backups acquire runtime/write.lock before sqlite3.backup.\n"
    ).encode("utf-8")
    doc_resp = core.dispatch(
        client=owner,
        operation="sync_document",
        context_id=ctx_id,
        idempotency_key="bench-doc-1",
        payload={
            "scope_id": "shared",
            "source_key": "bench/runbook.md",
            "original_filename": "runbook.md",
            "title": "Synthetic Runbook",
            "media_type": "text/markdown",
            "content_base64": base64.b64encode(md_bytes).decode("ascii"),
        },
    )
    BackgroundWorker(core).run_once()
    return {"document_id": doc_resp["data"]["document_id"]}


def run_benchmark() -> dict[str, object]:
    query = "What is the primary latency target and backup lock mechanism?"
    with tempfile.TemporaryDirectory(prefix="ai-memory-bench-") as tmp:
        config = MemoryConfig(
            data_root=Path(tmp) / "memory-home",
            repo_root=REPO_ROOT,
            gemini_answer_scopes=("shared",),
        )

        def mock_gemini_transport(url, body_obj, headers, timeout):
            # Extract first evidence chunk verbatim so citation verification passes deterministically
            prompt_text = body_obj["contents"][0]["parts"][0]["text"]
            ev_json = prompt_text.split("Evidence: ", 1)[1]
            ev_list = json.loads(ev_json)
            first = ev_list[0]
            quote = first["text"].strip().splitlines()[0][:180]
            ans = json.dumps(
                {
                    "answer": f"Based on {first['title']}, {quote}",
                    "evidence_status": "sufficient",
                    "missing_information": None,
                    "citations": [
                        {
                            "record_id": first["record_id"],
                            "revision": first["revision"],
                            "page": first.get("page"),
                            "quote": quote,
                        }
                    ],
                }
            )
            return {
                "candidates": [{"content": {"parts": [{"text": ans}]}}],
                "usageMetadata": {
                    "promptTokenCount": 420,
                    "candidatesTokenCount": 65,
                    "totalTokenCount": 485,
                    "cachedContentTokenCount": 0,
                },
            }

        mock_provider = GeminiAnswerProvider(
            api_key="synthetic-key",
            model="gemini-2.5-flash-mock",
            allowed_answer_scopes=("shared",),
            transport=mock_gemini_transport,
        )
        core = MemoryCore(config, answer_provider=mock_provider)
        try:
            owner, _ = core.access.create_token(label="bench-owner", allowed_scopes=["*"], can_write=True)
            _seed_synthetic_vault(core, owner)

            # Profile 1: Legacy expanded startup + search_memory + read_page (top 3)
            t0 = time.perf_counter()
            r1_open = core.dispatch(client=owner, operation="open_context", payload={"purpose": "p1", "detail_level": "expanded"})
            ctx1 = r1_open["data"]["context_id"]
            r1_search = core.dispatch(client=owner, operation="search_memory", context_id=ctx1, payload={"query": "SQLite WAL", "limit": 6})
            r1_reads = []
            for item in r1_search["data"]["results"][:3]:
                r1_reads.append(core.dispatch(client=owner, operation="read_page", context_id=ctx1, payload={"record_id": item["id"]}))
            p1_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            p1_bytes = serialized_utf8_bytes(r1_open) + serialized_utf8_bytes(r1_search) + sum(serialized_utf8_bytes(r) for r in r1_reads)

            # Profile 2: Compact startup + local answer_memory
            t0 = time.perf_counter()
            r2_open = core.dispatch(client=owner, operation="open_context", payload={"purpose": "p2"})
            ctx2 = r2_open["data"]["context_id"]
            r2_ans = core.dispatch(client=owner, operation="answer_memory", context_id=ctx2, payload={"query": query, "provider": "local"})
            p2_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            p2_bytes = serialized_utf8_bytes(r2_open) + serialized_utf8_bytes(r2_ans)

            # Profile 3: Compact startup + Gemini answer_memory (mock transport)
            t0 = time.perf_counter()
            r3_open = core.dispatch(client=owner, operation="open_context", payload={"purpose": "p3"})
            ctx3 = r3_open["data"]["context_id"]
            r3_ans = core.dispatch(client=owner, operation="answer_memory", context_id=ctx3, payload={"query": query, "provider": "gemini"})
            p3_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            p3_bytes = serialized_utf8_bytes(r3_open) + serialized_utf8_bytes(r3_ans)

            return {
                "synthetic_only": True,
                "note": "estimated_agent_context_tokens uses rough utf8_bytes/4 approximation; not billing tokens.",
                "profiles": {
                    "1_expanded_search_and_read_page": {
                        "response_bytes": p1_bytes,
                        "estimated_agent_context_tokens_approx": int(math.ceil(p1_bytes / 4.0)),
                        "provider_usage_tokens": None,
                        "latency_ms": p1_ms,
                        "records_read": len(r1_reads),
                    },
                    "2_compact_plus_local_answer_memory": {
                        "response_bytes": p2_bytes,
                        "estimated_agent_context_tokens_approx": int(math.ceil(p2_bytes / 4.0)),
                        "provider_usage_tokens": None,
                        "latency_ms": p2_ms,
                        "records_read": r2_ans["data"]["diagnostics"]["evidence_count"],
                    },
                    "3_compact_plus_gemini_answer_memory_mock": {
                        "response_bytes": p3_bytes,
                        "estimated_agent_context_tokens_approx": int(math.ceil(p3_bytes / 4.0)),
                        "provider_usage_tokens": r3_ans["data"].get("usage"),
                        "latency_ms": p3_ms,
                        "records_read": r3_ans["data"]["diagnostics"]["evidence_count"],
                    },
                },
            }
        finally:
            core.close()


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2))
