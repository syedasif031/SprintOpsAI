"""Focused regression checks for the SprintOps AI sign-in flow."""
import os
import secrets
import tempfile
import unittest
from pathlib import Path

import httpx

_test_directory = tempfile.TemporaryDirectory(prefix="sprintops-signin-")
os.environ["SPRINTOPS_TEST_DB"] = str(Path(_test_directory.name) / "signin.db")
os.environ["MODEL_TIMEOUT"] = "0.3"

import server  # noqa: E402  (database path must be set before importing the app)


class SignInFlowTests(unittest.IsolatedAsyncioTestCase):
    password = "SigninPass2026"

    async def asyncSetUp(self):
        server.init_db()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://test",
        )
        self.username = "login_" + secrets.token_hex(4)
        self.email = self.username + "@example.test"
        response = await self.client.post(
            "/api/auth/register",
            json={
                "username": self.username,
                "email": self.email,
                "password": self.password,
                "full_name": "Sign-in Test",
                "role": "project_manager",
            },
        )
        self.assertEqual(response.status_code, 201)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_frontend_homepage_is_served(self):
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers.get("content-type", ""))

    async def test_frontend_static_assets_are_served(self):
        for path in ("/app.js", "/styles.css"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200)

    async def test_login_accepts_case_insensitive_username_and_returns_session(self):
        response = await self.client.post(
            "/api/auth/login",
            json={"username": self.username.upper(), "password": self.password},
        )
        self.assertEqual(response.status_code, 200)
        token = response.json()["token"]
        self.assertTrue(token)

        current_user = await self.client.get(
            "/api/auth/me", headers={"Authorization": "Bearer " + token}
        )
        self.assertEqual(current_user.status_code, 200)
        self.assertEqual(current_user.json()["username"], self.username)

    async def test_login_accepts_case_insensitive_email(self):
        response = await self.client.post(
            "/api/auth/login",
            json={"username": self.email.upper(), "password": self.password},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("token"))

    async def test_wrong_password_is_rejected_with_generic_message(self):
        response = await self.client.post(
            "/api/auth/login",
            json={"username": self.username, "password": "WrongPassword1"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "Invalid username or password.")

    async def test_repeated_failures_are_rate_limited(self):
        credentials = {"username": self.username, "password": "WrongPassword1"}
        for _ in range(server.LOGIN_MAX_FAILS):
            response = await self.client.post("/api/auth/login", json=credentials)
            self.assertEqual(response.status_code, 401)

        limited = await self.client.post("/api/auth/login", json=credentials)
        self.assertEqual(limited.status_code, 429)


if __name__ == "__main__":
    unittest.main()
