"""Regression tests for the RAG-assisted architecture agent."""
import os
import unittest
from unittest.mock import AsyncMock

os.environ["SPRINTOPS_DISABLE_VECTOR_RAG"] = "1"
os.environ["OPENAI_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""

import architecture_agent as agent


def valid_design():
    return {
        "overview": "A web client calls a REST API that stores project data.",
        "components": [{"name": "Web client", "responsibility": "Collect requirements."}],
        "assumptions": ["The owner confirms retention rules."],
        "security_considerations": ["Enforce project access."],
        "ddl": (
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE);"
            "CREATE TABLE projects (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(id), name TEXT NOT NULL);"
        ),
        "endpoints": [
            {"method": "POST", "path": "/projects", "summary": "Create a project"},
            {"method": "GET", "path": "/projects/{id}", "summary": "Get project details"},
        ],
        "mermaid": "flowchart TD\n USER[User] --> API[REST API]\n API --> DB[(Database)]",
    }


def validate_ddl(ddl):
    import sqlite3
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(ddl)
        return True
    except sqlite3.Error:
        return False
    finally:
        db.close()


def fallback_builder(requirement):
    return {
        "overview": "Fallback overview for " + requirement,
        "components": [{"name": "API", "responsibility": "Handle requests."}],
        "assumptions": [], "security_considerations": [],
    }


class ArchitectureAgentTests(unittest.IsolatedAsyncioTestCase):
    def test_retrieval_prioritises_relevant_security_patterns(self):
        results = agent.retrieve_patterns_lexically("Users register, login and reset a password")
        self.assertIn("identity-security", [item["id"] for item in results])

    def test_prompt_uses_retrieved_reference_context(self):
        prompt = agent.build_architecture_prompt("Build a project dashboard", "Use primary and foreign keys.")
        self.assertIn("Build a project dashboard", prompt)
        self.assertIn("primary and foreign keys", prompt)
        self.assertIn("guidance only", prompt)

    def test_erd_contains_tables_and_foreign_key_relationships(self):
        erd = agent.ddl_to_erd_flowchart(valid_design()["ddl"])
        self.assertIn("users", erd)
        self.assertIn("projects", erd)
        self.assertIn("T1 --> T0", erd)

    async def test_agent_returns_validated_design_and_erd(self):
        model_call = AsyncMock(return_value=valid_design())
        result = await agent.run_architecture_agent(
            "Build project management with user registration and projects",
            model_call, "test-model", 11434, "test-embedding", 11436, 0.1,
            validate_ddl, fallback_builder,
        )
        self.assertIsNotNone(result)
        self.assertIn("erd_mermaid", result)
        self.assertEqual(result["generation_provider"], "ollama")
        self.assertIn(result["orchestration"], ("langgraph", "sequential"))
        self.assertTrue(result["rag_sources"])
        model_call.assert_awaited_once()

    async def test_invalid_model_output_is_rejected(self):
        model_call = AsyncMock(return_value={"ddl": "DROP TABLE users;"})
        result = await agent.run_architecture_agent(
            "Build a project dashboard", model_call, "test-model", 11434,
            "test-embedding", 11436, 0.1, validate_ddl, fallback_builder,
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
