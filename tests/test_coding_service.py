"""End-to-end multi-org RBAC test for `coding_service` against live Postgres + Fake LLM.

Proves:
- Unauthenticated calls rejected (401).
- /me exposes user_id, org_id, roles, and resolved permissions.
- Strict 1 sandbox per user (2 sessions for Alice share Alice's sandbox; Bob gets his own).
- Cross-user session isolation (404).
- Per-user credential resolution (Alice uses user_vault, Bob uses service_default).
- 3-role RBAC:
  - developer blocked from /admin/* (403).
  - org_admin scoped to own org only (403 on other org's users).
  - platform_admin sees all orgs.
- Quotas enforced (max_sessions -> 429) and admin writes recorded in admin_audit_log.
- Concurrent turns execute cleanly through WorkerPool + PostgresFileStore.
"""

from __future__ import annotations

import logging
import os
import sys
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["OPENHANDS_SUPPRESS_BANNER"] = "1"
warnings.filterwarnings("ignore", category=UserWarning)
logging.disable(logging.WARNING)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

from starlette.testclient import TestClient

from coding_service.api import create_app
from coding_service.config import Settings
from fake_llm import start_fake_llm_in_thread


def main() -> None:
    server, port = start_fake_llm_in_thread(quiet=True, delay_seconds=0.05)
    base_url = f"http://127.0.0.1:{port}/v1"

    settings = Settings(
        pg_dsn=os.getenv("CODING_PG_DSN", "postgresql://postgres:postgres@127.0.0.1:5432/openhands_poc"),
        pg_pool_min=2,
        pg_pool_max=10,
        identity_mode="dev",
        credential_mode="local",
        sandbox_mode="local",
        worker_threads=10,
        llm_model="openai/fake-coder",
        llm_base_url=base_url,
    )
    app = create_app(settings)

    run_tag = uuid.uuid4().hex[:6]
    alice_id = f"alice-{run_tag}"
    bob_id = f"bob-{run_tag}"
    org_a = f"acme-{run_tag}"
    org_b = f"globex-{run_tag}"

    alice = {"Authorization": f"Bearer dev:{alice_id}:{org_a}:developer"}
    bob = {"Authorization": f"Bearer dev:{bob_id}:{org_b}:developer"}
    acme_admin = {"Authorization": f"Bearer dev:boss-{run_tag}:{org_a}:org_admin"}
    plat_admin = {"Authorization": f"Bearer dev:root-{run_tag}:platform:platform_admin"}

    try:
        with TestClient(app) as client:
            # 1. Health & auth guard
            assert client.get("/health").status_code == 200
            assert client.get("/sandbox").status_code == 401
            me_alice = client.get("/me", headers=alice).json()
            assert me_alice["user_id"] == alice_id and me_alice["org_id"] == org_a
            assert "session:use" in me_alice["permissions"]
            assert "org:usage" not in me_alice["permissions"]
            print("[test] OK: health + 401 guard + /me permissions")

            # 2. Per-user credentials
            r = client.put("/credentials/llm", headers=alice, json={"api_key": "alice-secret-key"})
            assert r.status_code == 200 and r.json()["stored"] is True

            # 3. Strict 1 sandbox per user
            s_alice_1 = client.post("/sessions", headers=alice).json()
            s_alice_2 = client.post("/sessions", headers=alice).json()
            s_bob_1 = client.post("/sessions", headers=bob).json()
            assert s_alice_1["sandbox_id"] == s_alice_2["sandbox_id"]
            assert s_alice_1["sandbox_id"] != s_bob_1["sandbox_id"]
            print(
                f"[test] OK: 1-sandbox-per-user "
                f"(alice={s_alice_1['sandbox_id']}, bob={s_bob_1['sandbox_id']})"
            )

            # 4. Cross-user isolation
            assert client.get(f"/sessions/{s_bob_1['session_id']}", headers=alice).status_code == 404

            # 5. Concurrent turns
            def _post_turn(hdrs, sid, prompt):
                resp = client.post(f"/sessions/{sid}/turns", headers=hdrs, json={"prompt": prompt})
                assert resp.status_code == 200, f"turn failed: {resp.status_code} {resp.text}"
                return resp.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_a = pool.submit(_post_turn, alice, s_alice_1["session_id"], "Create hello.py and run it.")
                f_b = pool.submit(_post_turn, bob, s_bob_1["session_id"], "Create hello.py and run it.")
                res_a, res_b = f_a.result(), f_b.result()

            assert res_a["llm_key_source"] == "user_vault"
            assert res_b["llm_key_source"] == "service_default"
            assert res_a["event_count"] > 0 and res_b["event_count"] > 0
            print("[test] OK: concurrent turns + per-user credential routing")

            # 6. 3-role RBAC checks
            assert client.get("/admin/usage", headers=alice).status_code == 403
            assert client.put(
                f"/admin/users/{alice_id}/limits", headers=alice, json={"max_sessions": 99}
            ).status_code == 403

            # org_admin sees ONLY own org
            org_usage = client.get("/admin/usage", headers=acme_admin).json()
            assert org_usage["scope"] == f"org:{org_a}"
            assert all(row["org_id"] == org_a for row in org_usage["usage"])

            # org_admin blocked from modifying other org's user
            cross_org = client.put(
                f"/admin/users/{bob_id}/limits",
                headers=acme_admin,
                json={"max_sessions": 1, "org_id": org_a},
            )
            assert cross_org.status_code == 403

            # org_admin can set limit for own org user -> enforces 429 on 3rd session
            lim_resp = client.put(
                f"/admin/users/{alice_id}/limits",
                headers=acme_admin,
                json={"max_sessions": 2, "max_turns_day": 50},
            )
            assert lim_resp.status_code == 200
            assert client.post("/sessions", headers=alice).status_code == 429

            # platform_admin sees both orgs & audit log has the limits:set entry
            plat_usage = client.get("/admin/usage", headers=plat_admin).json()
            assert plat_usage["scope"] == "platform"
            orgs_seen = {row["org_id"] for row in plat_usage["usage"]}
            assert org_a in orgs_seen and org_b in orgs_seen

            audit = client.get("/admin/audit", headers=plat_admin).json()["events"]
            assert any(e["target_user_id"] == alice_id and e["action"] == "limits:set" for e in audit)
            print("[test] OK: 3-role RBAC + org scoping + 429 quota + audit log")

            # 7. OpenHands passthrough routes (owned directly by coding_service)
            info = client.get("/server_info").json()
            assert info["sdk_version"] == "1.73.1"

            oh_list = client.get("/api/v1/app-conversations/search", headers=alice).json()
            assert any(item["id"] == s_alice_1["session_id"] for item in oh_list["items"])

            oh_events = client.get(
                f"/api/v1/conversation/{s_alice_1['session_id']}/events/search?limit=50",
                headers=alice,
            ).json()
            assert len(oh_events["items"]) == res_a["event_count"]

            oh_count = client.get(
                f"/api/conversations/{s_alice_1['session_id']}/events/count",
                headers=alice,
            ).json()
            assert oh_count == res_a["event_count"]

            # Cross-user check on OpenHands route too
            assert client.get(
                f"/api/conversations/{s_bob_1['session_id']}",
                headers=alice,
            ).status_code == 404
            print(
                f"[test] OK: OpenHands /api/* passthrough verified "
                f"(sdk={info['sdk_version']}, events={oh_count})"
            )
            print("[test] PASS: Coding Service multi-org RBAC verification succeeded!")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
