"""Regression tests for AI-assisted task breakdown and Fibonacci estimation."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import server


class TaskBreakdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_ai_sizing_accepts_13_point_tasks_and_all_three_workstreams(self):
        generated = {
            "tasks": [
                {
                    "title": "Implement project creation API",
                    "description": "Create the project endpoint and persist validated project data for its owner.",
                    "role": "Backend",
                    "story_points": 13,
                    "acceptance_criteria": "Given valid details, when submitted, then the project is stored.",
                },
                {
                    "title": "Build project creation form",
                    "description": "Create an accessible form with loading, success, and recoverable validation states.",
                    "role": "Frontend",
                    "story_points": 5,
                    "acceptance_criteria": "Given valid details, when submitted, then the user sees the new project.",
                },
                {
                    "title": "Test project creation flow",
                    "description": "Cover valid submissions, invalid input, access control, and persistence behavior.",
                    "role": "QA",
                    "story_points": 3,
                    "acceptance_criteria": "Given valid and invalid inputs, when tested, then expected outcomes are verified.",
                },
            ]
        }
        model_call = AsyncMock(return_value=generated)
        with patch.object(server, "_call_model", model_call):
            tasks = await server.agent_tasks(
                "A project manager can create and manage projects.",
                {"endpoints": [{"method": "POST", "path": "/projects", "summary": "Create a project"}]},
            )

        self.assertEqual(len(tasks), 3)
        self.assertEqual({task["role"] for task in tasks}, {"Backend", "Frontend", "QA"})
        self.assertEqual(tasks[0]["story_points"], 13)
        self.assertIn("1,2,3,5,8,13", model_call.await_args.args[2])

    def test_fallback_breakdown_creates_backend_frontend_and_qa_tasks(self):
        tasks = server.fallback_tasks(
            "Build an online shop with a product catalog and inventory management."
        )

        self.assertTrue(tasks)
        self.assertEqual({task["role"] for task in tasks}, {"Backend", "Frontend", "QA"})
        self.assertTrue(all(task["story_points"] in server.FIB for task in tasks))
        self.assertTrue(all(len(task["acceptance_criteria"]) >= 20 for task in tasks))
        self.assertTrue(all(len(task["description"]) >= 25 for task in tasks))

    def test_13_point_work_can_be_split_into_5_and_8(self):
        self.assertEqual(server.SPLIT_MAP[13], (5, 8))


class TaskEstimationMigrationTests(unittest.TestCase):
    def test_existing_database_is_migrated_to_allow_13_points(self):
        with tempfile.TemporaryDirectory(prefix="sprintops-task-estimation-") as directory:
            database = Path(directory) / "legacy.db"
            old_schema = server.SCHEMA.replace(
                "story_points IN (1,2,3,5,8,13)",
                "story_points IN (1,2,3,5,8)",
            )
            self.assertNotEqual(old_schema, server.SCHEMA)

            connection = sqlite3.connect(database)
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(old_schema)
            now = server.now_iso()
            owner_id = connection.execute(
                "INSERT INTO users(username,email,password_hash,role,created_at) "
                "VALUES('manager','manager@example.com','hash','project_manager',?)",
                (now,),
            ).lastrowid
            project_id = connection.execute(
                "INSERT INTO projects(name,description,status,owner_id,updated_at) "
                "VALUES('Legacy project','Test','active',?,?)",
                (owner_id, now),
            ).lastrowid
            sprint_id = connection.execute(
                "INSERT INTO sprints(project_id,sprint_number,name,start_date,end_date,duration_days,status) "
                "VALUES(?,1,'Sprint 1','2026-11-09','2026-11-23',14,'planned')",
                (project_id,),
            ).lastrowid
            task_id = connection.execute(
                "INSERT INTO tasks(sprint_id,title,description,role,status,story_points,acceptance_criteria) "
                "VALUES(?,'Existing task','Preserve this task','Backend','todo',8,'Existing acceptance criteria')",
                (sprint_id,),
            ).lastrowid
            connection.execute(
                "INSERT INTO task_requirements(task_id,skill,weight) VALUES(?,?,1)",
                (task_id, "python"),
            )
            connection.commit()
            connection.close()

            with patch.dict(os.environ, {"SPRINTOPS_TEST_DB": str(database)}):
                server.init_db()

            connection = sqlite3.connect(database)
            connection.execute("PRAGMA foreign_keys=ON")
            task_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
            ).fetchone()[0]
            self.assertRegex(task_sql, r"story_points.*13")
            saved_task = connection.execute(
                "SELECT title,story_points FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            self.assertEqual(saved_task, ("Existing task", 8))
            self.assertEqual(
                connection.execute(
                    "SELECT skill FROM task_requirements WHERE task_id=?", (task_id,)
                ).fetchone()[0],
                "python",
            )
            connection.execute(
                "INSERT INTO tasks(sprint_id,title,description,role,status,story_points,acceptance_criteria) "
                "VALUES(?,'Large task','A large but valid estimate','Backend','todo',13,'Review before sprint commitment')",
                (sprint_id,),
            )
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            connection.close()


if __name__ == "__main__":
    unittest.main()
