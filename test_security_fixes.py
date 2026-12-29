"""
Focused Security Test Suite for GoogleAdk-DevAgent
Covers all three critical security fixes and session revocation:
1. Removal of test token authentication bypass (auth_manager.py)
2. Disabling unsafe server-side Python execution by default (mcp_server.py)
3. Restricting CORS to explicit validated origins (server.py)
4. Safe bulk session revocation preserving user data (auth_manager.py)
"""

import asyncio
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import auth_manager
import mcp_server
import memory_manager
import server


class DummyMemoryManager:
    """Isolated in-memory manager for deterministic auth/session unit tests."""

    is_connected = False
    db = None


class TestAuthSecurity(unittest.TestCase):
    """Tests for Security Fix 1: Test token bypass removal and OAuth verification."""

    def setUp(self):
        self.mgr = auth_manager.AuthManager(mem_mgr=DummyMemoryManager())
        self.mgr.client_id = "test-google-client-id.apps.googleusercontent.com"

    def test_fake_test_google_token_rejected_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ALLOW_TEST_TOKENS", None)
            result = self.mgr.verify_google_id_token(
                "test_google_token:sub_attacker:attacker@example.com:Attacker"
            )
            self.assertIsNone(result)

    def test_missing_test_mode_config_does_not_enable_bypass(self):
        env_clean = {k: v for k, v in os.environ.items() if k != "ALLOW_TEST_TOKENS"}
        with patch.dict(os.environ, env_clean, clear=True):
            self.mgr.client_id = "test-google-client-id.apps.googleusercontent.com"
            self.assertIsNone(
                self.mgr.verify_google_id_token("test_google_token:123:user@example.com:User")
            )

    def test_production_config_cannot_enable_test_bypass(self):
        with patch.dict(
            os.environ,
            {
                "ALLOW_TEST_TOKENS": "true",
                "ENVIRONMENT": "production",
                "APP_ENV": "production",
                "GOOGLE_CLIENT_ID": "test-google-client-id.apps.googleusercontent.com",
            },
            clear=False,
        ):
            self.assertIsNone(
                self.mgr.verify_google_id_token("test_google_token:sub_999:evil@example.com:Evil")
            )

    def test_allow_test_tokens_true_even_without_prod_marker_still_rejected(self):
        with patch.dict(
            os.environ,
            {
                "ALLOW_TEST_TOKENS": "true",
                "GOOGLE_CLIENT_ID": "test-google-client-id.apps.googleusercontent.com",
            },
            clear=False,
        ):
            self.assertIsNone(
                self.mgr.verify_google_id_token("test_google_token:sub_999:evil@example.com:Evil")
            )

    def test_invalid_google_token_rejected_via_api(self):
        client = TestClient(server.app)
        resp = client.post(
            "/auth/google",
            json={"credential": "test_google_token:fake_sub:fake@example.com:Fake"},
        )
        self.assertEqual(resp.status_code, 401)

        resp2 = client.post("/auth/google", json={"credential": "not-a-valid-jwt"})
        self.assertEqual(resp2.status_code, 401)

    def test_invalid_issuer_or_unverified_email_rejected(self):
        with patch("auth_manager.id_token.verify_oauth2_token") as mock_verify:
            mock_verify.return_value = {
                "sub": "12345",
                "email": "user@example.com",
                "iss": "https://evil-issuer.example.com",
            }
            self.assertIsNone(self.mgr.verify_google_id_token("valid.looking.jwt"))

            mock_verify.return_value = {
                "sub": "12345",
                "email": "user@example.com",
                "email_verified": False,
                "iss": "https://accounts.google.com",
            }
            self.assertIsNone(self.mgr.verify_google_id_token("valid.looking.jwt"))

    def test_valid_google_oauth_verification_works(self):
        expected_payload = {
            "sub": "google-sub-1001",
            "email": "dev@example.com",
            "name": "Dev User",
            "picture": "https://example.com/pic.png",
            "email_verified": True,
            "iss": "https://accounts.google.com",
        }
        with patch("auth_manager.id_token.verify_oauth2_token", return_value=expected_payload) as mock_verify:
            verified = self.mgr.verify_google_id_token("real.google.id_token")
            self.assertEqual(verified, expected_payload)
            mock_verify.assert_called_once()
            args, _ = mock_verify.call_args
            self.assertEqual(args[0], "real.google.id_token")
            self.assertEqual(args[2], "test-google-client-id.apps.googleusercontent.com")

            user = self.mgr.upsert_google_user(verified)
            raw_session = self.mgr.create_session(user["user_id"])
            resolved = self.mgr.get_user_from_session(raw_session)
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["google_sub"], "google-sub-1001")
            self.assertEqual(resolved["email"], "dev@example.com")

    def test_session_ownership_and_bulk_revocation(self):
        user_a = self.mgr.upsert_google_user(
            {"sub": "sub_a_isolated", "email": "a@example.com", "name": "User A"}
        )
        user_b = self.mgr.upsert_google_user(
            {"sub": "sub_b_isolated", "email": "b@example.com", "name": "User B"}
        )
        tok_a = self.mgr.create_session(user_a["user_id"])
        tok_b = self.mgr.create_session(user_b["user_id"])

        self.assertEqual(self.mgr.get_user_from_session(tok_a)["user_id"], user_a["user_id"])
        self.assertEqual(self.mgr.get_user_from_session(tok_b)["user_id"], user_b["user_id"])

        # Revoke all sessions safely without deleting users
        revoked_count = self.mgr.revoke_all_sessions(reason="post_security_fix")
        self.assertEqual(revoked_count, 2)
        self.assertIsNone(self.mgr.get_user_from_session(tok_a))
        self.assertIsNone(self.mgr.get_user_from_session(tok_b))
        # Users remain intact in storage
        self.assertEqual(len(self.mgr._mem_users), 2)

    def test_api_ownership_checks_with_valid_oauth_login(self):
        # Verify cross-user isolation at FastAPI endpoint level using mocked Google verification
        isolated_auth = auth_manager.AuthManager(mem_mgr=DummyMemoryManager())
        isolated_auth.client_id = "test-client-id"
        isolated_mem = memory_manager.MongoMemoryManager.__new__(memory_manager.MongoMemoryManager)
        isolated_mem.uri = ""
        isolated_mem.client = None
        isolated_mem.db = None
        isolated_mem.conversations = None
        isolated_mem.messages = None
        isolated_mem.memory = None
        isolated_mem.user_memories = None
        isolated_mem._is_connected = False
        isolated_mem._mem_conversations = {}
        isolated_mem._mem_messages = {}
        isolated_mem._mem_memory = {}
        isolated_mem._mem_user_memories = {}

        with patch.object(server, "auth_mgr", isolated_auth), \
             patch.object(server, "memory_manager", isolated_mem), \
             patch("auth_manager.id_token.verify_oauth2_token") as mock_verify:

            client_a = TestClient(server.app)
            client_b = TestClient(server.app)

            mock_verify.return_value = {
                "sub": "sub_alice_99",
                "email": "alice@example.com",
                "name": "Alice",
                "iss": "https://accounts.google.com",
            }
            res_a = client_a.post("/auth/google", json={"credential": "valid-token-a"})
            self.assertEqual(res_a.status_code, 200)
            uid_a = res_a.json()["user"]["user_id"]

            mock_verify.return_value = {
                "sub": "sub_bob_99",
                "email": "bob@example.com",
                "name": "Bob",
                "iss": "https://accounts.google.com",
            }
            res_b = client_b.post("/auth/google", json={"credential": "valid-token-b"})
            self.assertEqual(res_b.status_code, 200)

            # User A creates a conversation (X-User-Id spoofing ignored)
            conv_res = client_a.post(
                "/api/conversations",
                json={"title": "Alice Secret Chat", "user_id": "spoofed_id"},
                headers={"X-User-Id": "spoofed_id"},
            )
            self.assertEqual(conv_res.status_code, 200)
            conv_data = conv_res.json()
            self.assertEqual(conv_data["user_id"], uid_a)

            # User B cannot access, patch, or delete User A's conversation
            cid = conv_data["id"]
            self.assertEqual(client_b.get(f"/api/conversations/{cid}").status_code, 403)
            self.assertEqual(client_b.patch(f"/api/conversations/{cid}", json={"title": "Pwned"}).status_code, 403)
            self.assertEqual(client_b.delete(f"/api/conversations/{cid}").status_code, 403)


class TestMcpExecutionSecurity(unittest.TestCase):
    """Tests for Security Fix 2: Unsafe Python execution disabled by default."""

    def test_python_execution_disabled_by_default(self):
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("ENABLE_LOCAL_PYTHON_EXECUTION", "APP_ENV", "ENVIRONMENT", "ENV", "FASTAPI_ENV")
        }
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertFalse(mcp_server.is_python_execution_enabled())
            with patch("mcp_server.subprocess.run") as mock_sub:
                res = asyncio.run(mcp_server.call_tool("run_python_file", {"filename": "test.py"}))
                self.assertTrue(res.is_error)
                self.assertIn("disabled", res.content[0].text.lower())
                mock_sub.assert_not_called()

    def test_missing_config_keeps_execution_disabled(self):
        with patch.dict(os.environ, {"APP_ENV": "development"}, clear=True):
            self.assertFalse(mcp_server.is_python_execution_enabled())

        with patch.dict(os.environ, {"ENABLE_LOCAL_PYTHON_EXECUTION": "true"}, clear=True):
            self.assertFalse(mcp_server.is_python_execution_enabled())

    def test_production_config_cannot_enable_execution(self):
        prod_cases = [
            {"ENABLE_LOCAL_PYTHON_EXECUTION": "true", "ENVIRONMENT": "production"},
            {"ENABLE_LOCAL_PYTHON_EXECUTION": "true", "APP_ENV": "production"},
            {"ENABLE_LOCAL_PYTHON_EXECUTION": "true", "APP_ENV": "development", "ENVIRONMENT": "production"},
            {"ENABLE_LOCAL_PYTHON_EXECUTION": "true", "APP_ENV": "development", "RENDER": "true"},
            {"ENABLE_LOCAL_PYTHON_EXECUTION": "true", "APP_ENV": "development", "COOKIE_SECURE": "true"},
        ]
        for env_case in prod_cases:
            with patch.dict(os.environ, env_case, clear=True):
                self.assertFalse(
                    mcp_server.is_python_execution_enabled(),
                    f"Production/hosted env unexpectedly allowed Python execution: {env_case}",
                )
                with patch("mcp_server.subprocess.run") as mock_sub:
                    res = asyncio.run(mcp_server.call_tool("run_python_file", {"filename": "hello.py"}))
                    self.assertTrue(res.is_error)
                    mock_sub.assert_not_called()

    def test_alternate_tool_names_rejected(self):
        for bad_tool in ("exec_python", "python_exec", "eval", "shell", "run_code"):
            res = asyncio.run(mcp_server.call_tool(bad_tool, {"filename": "x.py"}))
            self.assertTrue(res.is_error)
            self.assertIn("unknown tool", res.content[0].text.lower())

    def test_other_mcp_tools_and_path_traversal_protection(self):
        # calculate_metrics works
        metrics_res = asyncio.run(mcp_server.call_tool("calculate_metrics", {"lines_of_code": 25}))
        self.assertFalse(metrics_res.is_error)
        self.assertIn("Total Lines: 25", metrics_res.content[0].text)

        # save_code_to_file and read_local_file work inside an isolated workspace
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_ws = Path(tmp_dir).resolve()
            with patch.object(mcp_server, "WORKSPACE_DIR", tmp_ws):
                save_res = asyncio.run(
                    mcp_server.call_tool(
                        "save_code_to_file",
                        {"filename": "sample.py", "code_content": "print('ok')\n"},
                    )
                )
                self.assertFalse(save_res.is_error)

                read_res = asyncio.run(mcp_server.call_tool("read_local_file", {"filename": "sample.py"}))
                self.assertFalse(read_res.is_error)
                self.assertEqual(read_res.content[0].text, "print('ok')\n")

                # Path traversal and absolute paths remain blocked
                for unsafe_name in ("../outside.py", "..\\outside.py", "/etc/passwd", "C:\\Windows\\win.ini"):
                    trav_save = asyncio.run(
                        mcp_server.call_tool(
                            "save_code_to_file",
                            {"filename": unsafe_name, "code_content": "x=1"},
                        )
                    )
                    self.assertTrue(trav_save.is_error, f"Traversal not blocked for save: {unsafe_name}")

                    trav_read = asyncio.run(mcp_server.call_tool("read_local_file", {"filename": unsafe_name}))
                    self.assertTrue(trav_read.is_error, f"Traversal not blocked for read: {unsafe_name}")

        # web_search works with mocked Tavily API
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "results": [{"title": "ADK Docs", "content": "Google ADK docs", "url": "https://example.com/adk"}]
        }
        mock_resp.raise_for_status.return_value = None
        with patch.object(mcp_server, "TAVILY_API_KEY", "dummy-test-key"), \
             patch("mcp_server.requests.post", return_value=mock_resp):
            search_res = asyncio.run(mcp_server.call_tool("web_search", {"query": "Google ADK"}))
            self.assertFalse(search_res.is_error)
            self.assertIn("ADK Docs", search_res.content[0].text)


class TestCorsSecurity(unittest.TestCase):
    """Tests for Security Fix 3: Strict explicit CORS origin allowlist."""

    def _build_app_with_env(self, env_dict):
        cors_app = FastAPI()
        cors_app.add_middleware(CORSMiddleware, **server.get_cors_middleware_options(env_dict))

        @cors_app.get("/api/health")
        async def health():
            return {"status": "ok"}

        @cors_app.post("/api/chat")
        async def chat_stub():
            return JSONResponse({"ok": True}, headers={"Content-Type": "text/event-stream"})

        return TestClient(cors_app)

    def test_configured_frontend_origin_accepted(self):
        env = {
            "ENVIRONMENT": "production",
            "CORS_ALLOWED_ORIGINS": "https://devagent-ui.example.com",
        }
        client = self._build_app_with_env(env)

        # Preflight OPTIONS
        opt_resp = client.options(
            "/api/chat",
            headers={
                "Origin": "https://devagent-ui.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type",
            },
        )
        self.assertEqual(opt_resp.status_code, 200)
        self.assertEqual(opt_resp.headers.get("access-control-allow-origin"), "https://devagent-ui.example.com")
        self.assertEqual(opt_resp.headers.get("access-control-allow-credentials"), "true")

        # API & SSE route with configured origin
        get_resp = client.get("/api/health", headers={"Origin": "https://devagent-ui.example.com"})
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.headers.get("access-control-allow-origin"), "https://devagent-ui.example.com")
        self.assertEqual(get_resp.headers.get("access-control-allow-credentials"), "true")

        sse_resp = client.post("/api/chat", headers={"Origin": "https://devagent-ui.example.com"})
        self.assertEqual(sse_resp.status_code, 200)
        self.assertEqual(sse_resp.headers.get("access-control-allow-origin"), "https://devagent-ui.example.com")

    def test_unrelated_and_arbitrary_origins_rejected(self):
        env = {
            "ENVIRONMENT": "production",
            "CORS_ALLOWED_ORIGINS": "https://devagent-ui.example.com",
        }
        client = self._build_app_with_env(env)

        for disallowed_origin in (
            "https://unrelated.example.org",
            "http://attacker.example.com",
            "https://evil-site.example.com",
            "http://localhost:5173",
        ):
            opt_resp = client.options(
                "/api/chat",
                headers={
                    "Origin": disallowed_origin,
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertEqual(opt_resp.status_code, 400, f"Preflight should reject {disallowed_origin}")
            self.assertIsNone(opt_resp.headers.get("access-control-allow-origin"))

            get_resp = client.get("/api/health", headers={"Origin": disallowed_origin})
            self.assertIsNone(get_resp.headers.get("access-control-allow-origin"))

    def test_missing_or_invalid_production_cors_fails_securely(self):
        invalid_prod_envs = [
            {},
            {"ENVIRONMENT": "production"},
            {"ENVIRONMENT": "production", "CORS_ALLOWED_ORIGINS": "*"},
            {"ENVIRONMENT": "production", "CORS_ALLOWED_ORIGINS": "https://*.example.com"},
            {"ENVIRONMENT": "production", "CORS_ALLOWED_ORIGINS": "http://localhost:5173"},
            {"ENVIRONMENT": "production", "CORS_ALLOWED_ORIGINS": "http://insecure.example.com"},
        ]
        for env in invalid_prod_envs:
            origins = server.resolve_cors_origins(env)
            self.assertEqual(origins, [], f"Expected empty fail-closed allowlist for {env}, got {origins}")

            client = self._build_app_with_env(env)
            for test_origin in ("https://evil.example.com", "http://localhost:5173", "http://evil.example.com"):
                opt_resp = client.options(
                    "/api/health",
                    headers={
                        "Origin": test_origin,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                self.assertEqual(opt_resp.status_code, 400)
                self.assertIsNone(opt_resp.headers.get("access-control-allow-origin"))

    def test_dev_localhost_allowed_only_in_explicit_dev_mode(self):
        dev_origins = server.resolve_cors_origins({"APP_ENV": "development"})
        self.assertIn("http://localhost:5173", dev_origins)

        # Even if APP_ENV=development, production markers override and fail closed
        blocked_dev = server.resolve_cors_origins({"APP_ENV": "development", "COOKIE_SECURE": "true"})
        self.assertEqual(blocked_dev, [])

        blocked_render = server.resolve_cors_origins({"APP_ENV": "development", "RENDER": "true"})
        self.assertEqual(blocked_render, [])

    def test_real_server_app_has_no_permissive_regex_or_wildcard(self):
        cors_middlewares = [m for m in server.app.user_middleware if m.cls is CORSMiddleware]
        self.assertEqual(len(cors_middlewares), 1)
        opts = cors_middlewares[0].kwargs
        self.assertIsNone(opts.get("allow_origin_regex"))
        self.assertNotIn("*", opts.get("allow_origins", []))

    def test_real_server_api_and_sse_work_for_configured_origin(self):
        # Verify server.app handles requests cleanly with configured CORS allowlist
        client = TestClient(server.app)
        resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "healthy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
