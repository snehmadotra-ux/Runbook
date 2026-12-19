"""Concurrency benchmark: how many parallel OpenHands sessions can one Python worker handle?

Runs ladders (e.g. 5, 15, 30, 50) of concurrent OpenHands `Conversation` instances
against an in-process Fake LLM server with configurable simulated latency.

Usage:
  poc/.venv/Scripts/python poc/bench_concurrency.py --levels 5,15,30,50 --llm-delay 0.05
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import logging
import os
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

os.environ["OPENHANDS_SUPPRESS_BANNER"] = "1"
warnings.filterwarnings("ignore", category=UserWarning)
logging.disable(logging.WARNING)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_llm import start_fake_llm_in_thread
from sandbox_backend import LocalTempBackend


def _rss_mb() -> float:
    """Zero-dependency RSS measurement for Windows (and Unix fallback)."""
    if sys.platform == "win32":
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        get_mem = kernel32.K32GetProcessMemoryInfo
        get_mem.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        get_mem.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if get_mem(handle, ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / (1024 * 1024)
        return 0.0

    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024


def _run_one_session(
    session_idx: int,
    base_url: str,
    pg_pool=None,
) -> tuple[bool, float, str]:
    import uuid
    from openhands.sdk import LLM, Agent, Conversation, Tool
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    import sandbox_tools

    t0 = time.perf_counter()
    backend = LocalTempBackend()
    sandbox_tools.set_active_backend(backend)
    try:
        llm = LLM(
            model="openai/fake-coder",
            api_key="fake-key",
            base_url=base_url,
        )
        agent = Agent(
            llm=llm,
            tools=[
                Tool(name="sandbox_write"),
                Tool(name="sandbox_run"),
            ],
        )
        if pg_pool is not None:
            from pg_filestore import PostgresFileStore

            session_id = uuid.uuid4()
            store = PostgresFileStore(str(session_id), pg_pool)
            conv = LocalConversation(
                agent=agent,
                workspace=str(backend.root),
                conversation_id=session_id,
                file_store=store,
                visualizer=None,
            )
        else:
            conv = Conversation(agent=agent, workspace=str(backend.root), visualizer=None)
        conv.send_message(f"[session {session_idx}] Create hello.py and run it.")
        conv.run()
        hello_exists = (backend.root / "hello.py").exists()
        elapsed = time.perf_counter() - t0
        return hello_exists, elapsed, "" if hello_exists else "hello.py missing"
    except Exception as exc:  # noqa: BLE001
        elapsed = time.perf_counter() - t0
        return False, elapsed, f"{type(exc).__name__}: {exc}"
    finally:
        sandbox_tools.set_active_backend(None)
        backend.close()


def _sample_peak_rss(stop_event: threading.Event, peak_box: list[float]) -> None:
    while not stop_event.is_set():
        rss = _rss_mb()
        if rss > peak_box[0]:
            peak_box[0] = rss
        time.sleep(0.02)


def run_level(concurrency: int, base_url: str, pg_pool=None) -> None:
    gc.collect()
    rss_before = _rss_mb()
    peak_box = [rss_before]
    stop = threading.Event()
    sampler = threading.Thread(target=_sample_peak_rss, args=(stop, peak_box), daemon=True)
    sampler.start()

    ok = 0
    fail = 0
    errors: list[str] = []
    latencies: list[float] = []
    t_start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [pool.submit(_run_one_session, i, base_url, pg_pool) for i in range(concurrency)]
        for fut in as_completed(futs):
            success, elapsed, err = fut.result()
            latencies.append(elapsed)
            if success:
                ok += 1
            else:
                fail += 1
                if len(errors) < 3:
                    errors.append(err)

    wall = time.perf_counter() - t_start
    stop.set()
    sampler.join(timeout=1.0)
    peak_rss = max(peak_box[0], _rss_mb())
    gc.collect()
    rss_after = _rss_mb()

    latencies.sort()
    p50 = latencies[len(latencies) // 2] if latencies else 0.0
    p95 = latencies[int(len(latencies) * 0.95) - 1] if latencies else 0.0
    delta_peak = peak_rss - rss_before
    per_session_mb = delta_peak / concurrency if concurrency else 0.0
    retained_mb = rss_after - rss_before

    print(
        f"N={concurrency:3d} | ok={ok:3d} fail={fail:2d} | "
        f"wall={wall:5.2f}s ({ok / wall:5.1f} sess/s) | "
        f"p50={p50:4.2f}s p95={p95:4.2f}s | "
        f"rss_before={rss_before:6.1f}MB peak={peak_rss:6.1f}MB (+{per_session_mb:4.2f}MB/sess) "
        f"after_gc={rss_after:6.1f}MB (retained={retained_mb:+5.1f}MB)"
    )
    for err in errors:
        print(f"   sample error: {err}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark concurrent OpenHands SDK sessions.")
    parser.add_argument("--levels", default="5,15,30,50", help="Comma-separated concurrency levels")
    parser.add_argument("--llm-delay", type=float, default=0.05, help="Simulated LLM latency per call (s)")
    parser.add_argument("--pg-dsn", default=None, help="Enable PostgresFileStore using this DSN")
    parser.add_argument("--pg-pool-size", type=int, default=20, help="Max psycopg pool size")
    args = parser.parse_args()

    levels = [int(x.strip()) for x in args.levels.split(",") if x.strip()]

    # Warm up SDK imports before measuring baseline RSS.
    import openhands.sdk  # noqa: F401
    import sandbox_tools  # noqa: F401

    pg_pool = None
    if args.pg_dsn:
        from psycopg_pool import ConnectionPool
        from pg_filestore import PostgresFileStore

        pg_pool = ConnectionPool(conninfo=args.pg_dsn, min_size=2, max_size=args.pg_pool_size, open=True)
        PostgresFileStore.ensure_schema(pg_pool)

    server, port = start_fake_llm_in_thread(quiet=True, delay_seconds=args.llm_delay)
    base_url = f"http://127.0.0.1:{port}/v1"
    store_label = f"PostgresFileStore(pool={args.pg_pool_size})" if pg_pool else "InMemoryFileStore"
    print(
        f"[bench] OpenHands SDK concurrency ladder: {levels} "
        f"(store={store_label}, fake_llm delay={args.llm_delay}s/call)"
    )
    print(f"[bench] Baseline RSS after import: {_rss_mb():.1f} MB")
    print("-" * 115)

    try:
        for n in levels:
            run_level(n, base_url, pg_pool=pg_pool)
        if pg_pool is not None:
            with pg_pool.connection() as conn:
                sessions, rows = conn.execute(
                    "SELECT count(DISTINCT session_id), count(*) FROM openhands_files"
                ).fetchone()
            print(f"[bench] Postgres totals: distinct_sessions={sessions}, total_rows={rows}")
    finally:
        if pg_pool is not None:
            pg_pool.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
