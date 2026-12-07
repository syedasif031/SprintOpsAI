"""Regression tests for developer matching, GitHub evidence, risk alerts and release notes."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_test_directory = tempfile.TemporaryDirectory(prefix="sprintops-developer-risk-")
os.environ["SPRINTOPS_TEST_DB"] = str(Path(_test_directory.name) / "developer-risk.db")

import server


class DeveloperRiskTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(server.SCHEMA)
        now = server.now_iso()
        self.owner_id = self.db.execute(
            "INSERT INTO users(username,email,password_hash,full_name,role,created_at) "
            "VALUES('manager','manager@example.com','hash','Manager','project_manager',?)",
            (now,),
        ).lastrowid
        self.project_id = self.db.execute(
            "INSERT INTO projects(name,description,status,owner_id,updated_at) "
            "VALUES('Test Project','Test','active',?,?)",
            (self.owner_id, now),
        ).lastrowid
        today = datetime.now(timezone.utc).date()
        self.sprint_id = self.db.execute(
            "INSERT INTO sprints(project_id,sprint_number,name,start_date,end_date,duration_days,status) "
            "VALUES(?,1,'Sprint 1',?,?,14,'active')",
            (self.project_id, today.isoformat(), (today + timedelta(days=5)).isoformat()),
        ).lastrowid
        self.task_id = self.db.execute(
            "INSERT INTO tasks(sprint_id,title,description,role,status,story_points,acceptance_criteria) "
            "VALUES(?,'Build API','Build a REST API','Backend','in_progress',3,'API works')",
            (self.sprint_id,),
        ).lastrowid
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def add_developer(self, username, skills):
        now = server.now_iso()
        user_id = self.db.execute(
            "INSERT INTO users(username,email,password_hash,full_name,role,created_at) "
            "VALUES(?,?,?, ?,'developer',?)",
            (username, username + "@example.com", "hash", username.title(), now),
        ).lastrowid
        self.db.execute(
            "INSERT INTO developer_profiles(user_id,full_name,experience_years,availability,updated_at) "
            "VALUES(?,?,2,'available',?)",
            (user_id, username.title(), now),
        )
        for skill in skills:
            self.db.execute(
                "INSERT INTO developer_skills(user_id,skill,proficiency,source,evidence,created_at) "
                "VALUES(?,?,4,'github','Public repository evidence',?)",
                (user_id, skill, now),
            )
        self.db.commit()
        return user_id

    def test_github_skill_extraction_uses_public_language_and_known_topics(self):
        repositories = [
            {"full_name": "asif/api", "language": "Python", "topics": ["fastapi", "docker"]},
            {"full_name": "asif/web", "language": "JavaScript", "topics": ["react"]},
            {"full_name": "asif/fork", "language": "Go", "topics": ["fastapi"], "fork": True},
            {"full_name": "asif/archive", "language": "Rust", "topics": [], "archived": True},
            {"full_name": "asif/private", "language": "C++", "topics": ["docker"], "private": True},
        ]
        skills = server.extract_github_skills(repositories)
        self.assertIn("python", skills)
        self.assertIn("fastapi", skills)
        self.assertIn("docker", skills)
        self.assertIn("javascript", skills)
        self.assertIn("react", skills)
        self.assertNotIn("go", skills)
        self.assertNotIn("rust", skills)
        self.assertNotIn("c++", skills)

    def test_matching_returns_only_top_two_ranked_developers(self):
        self.db.execute(
            "INSERT INTO task_requirements(task_id,skill,weight) VALUES(?,?,1)",
            (self.task_id, "python"),
        )
        self.add_developer("devone", ["python", "fastapi"])
        self.add_developer("devtwo", ["python"])
        self.add_developer("devthree", ["javascript"])
        ranked = server.rank_task_matches(self.db, self.task_id)
        top_two = server.top_two_developer_matches(ranked)
        self.assertEqual(len(top_two), 2)
        self.assertGreaterEqual(top_two[0]["compatibility"], top_two[1]["compatibility"])
        self.assertIn("github", top_two[0]["evidence_sources"])

    def test_manual_profile_update_preserves_github_evidence(self):
        developer_id = self.add_developer("asifdev", ["python"])
        server.save_profile(self.db, developer_id, "Asif Dev", skills=["javascript"])
        sources = {row["source"] for row in self.db.execute(
            "SELECT source FROM developer_skills WHERE user_id=?", (developer_id,)
        ).fetchall()}
        self.assertIn("github", sources)
        self.assertIn("manual", sources)

    def test_unreviewed_pull_request_over_48_hours_creates_risk_alert(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat(timespec="seconds")
        self.db.execute(
            "INSERT INTO pull_requests(project_id,sprint_id,task_id,pr_number,title,state,review_status,"
            "created_at,review_assigned_at,is_demo) VALUES(?,?,?,'PR-1','Waiting review','open','pending',?,?,0)",
            (self.project_id, self.sprint_id, self.task_id, old, old),
        )
        result = server.assess_sprint_risk(self.db, self.project_id, self.sprint_id)
        self.assertTrue(result["factors"]["waiting_pull_requests"][0]["stalled"])
        self.assertGreater(result["risk_score"], 70)
        alert = self.db.execute(
            "SELECT id FROM risk_alerts WHERE project_id=? AND status='open'",
            (self.project_id,),
        ).fetchone()
        self.assertIsNotNone(alert)

    def test_release_notes_are_created_when_every_sprint_task_is_done(self):
        second_task_id = self.db.execute(
            "INSERT INTO tasks(sprint_id,title,description,role,status,story_points,acceptance_criteria) "
            "VALUES(?,'Write tests','Add regression tests','QA','in_progress',2,'Tests pass')",
            (self.sprint_id,),
        ).lastrowid
        self.db.execute("UPDATE tasks SET status='done' WHERE id=?", (self.task_id,))
        self.assertIsNone(server.maybe_generate_release_notes_for_completed_sprint(
            self.db, self.project_id, self.sprint_id, self.owner_id))
        self.db.execute("UPDATE tasks SET status='done' WHERE id=?", (second_task_id,))
        note = server.maybe_generate_release_notes_for_completed_sprint(
            self.db, self.project_id, self.sprint_id, self.owner_id)
        self.assertIsNotNone(note)
        self.assertEqual(note["task_count"], 2)
        again = server.maybe_generate_release_notes_for_completed_sprint(
            self.db, self.project_id, self.sprint_id, self.owner_id)
        self.assertEqual(note["id"], again["id"])
        count = self.db.execute(
            "SELECT COUNT(*) FROM release_notes WHERE project_id=? AND sprint_id=?",
            (self.project_id, self.sprint_id),
        ).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
