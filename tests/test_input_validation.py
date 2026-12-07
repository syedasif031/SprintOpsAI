"""Regression checks for API request input validation."""
import os
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

_test_directory = tempfile.TemporaryDirectory(prefix="sprintops-validation-")
os.environ["SPRINTOPS_TEST_DB"] = str(Path(_test_directory.name) / "validation.db")

import server


class InputValidationTests(unittest.TestCase):
    def assert_invalid(self, model, payload):
        with self.assertRaises(ValidationError):
            model.model_validate(payload)

    def test_project_description_is_trimmed_and_bounded(self):
        project = server.ProjectIn.model_validate(
            {"name": "Valid project", "description": "  A description  "}
        )
        self.assertEqual(project.description, "A description")
        self.assert_invalid(
            server.ProjectIn,
            {"name": "Valid project", "description": "x" * 1001},
        )

    def test_profile_skills_are_bounded_and_normalized(self):
        profile = server.DeveloperProfileIn.model_validate(
            {"full_name": "Developer", "skills": [" Python ", "python"]}
        )
        self.assertEqual(profile.skills, ["python"])
        self.assert_invalid(
            server.DeveloperProfileIn,
            {"full_name": "Developer", "skills": ["x" * 51]},
        )
        self.assert_invalid(
            server.DeveloperProfileIn,
            {"full_name": "Developer", "skills": ["python"] * 41},
        )

    def test_task_updates_validate_values_and_text_lengths(self):
        task = server.TaskUpdateIn.model_validate(
            {"title": "  Build API  ", "status": "in_progress", "story_points": 13}
        )
        self.assertEqual(task.title, "Build API")
        self.assertEqual(task.story_points, 13)
        for payload in (
            {"title": " "},
            {"title": "x" * 201},
            {"title": None},
            {"status": "blocked"},
            {"role": "Unknown"},
            {"story_points": 4},
            {"story_points": 7},
            {"story_points": True},
            {"description": "x" * 4001},
            {"acceptance_criteria": "x" * 4001},
            {"required_skills": ["x" * 51]},
            {"required_skills": ["python"] * 21},
            {"required_skills": None},
        ):
            self.assert_invalid(server.TaskUpdateIn, payload)

    def test_assignment_and_release_note_ids_must_be_positive(self):
        self.assert_invalid(server.TaskAssignIn, {"developer_id": 0})
        self.assert_invalid(server.TaskAssignIn, {"developer_id": -1})
        self.assert_invalid(server.TaskAssignIn, {"developer_id": True})
        self.assert_invalid(server.ReleaseNotesIn, {"sprint_id": 0})
        self.assert_invalid(server.ReleaseNotesIn, {"sprint_id": -1})
        self.assert_invalid(server.ReleaseNotesIn, {"sprint_id": True})

    def test_pull_request_metadata_is_validated(self):
        pr = server.PullRequestIn.model_validate(
            {
                "task_id": 1,
                "title": "  Add API  ",
                "pr_number": "  PR-42 ",
                "created_at": "2026-11-08T12:00:00Z",
            }
        )
        self.assertEqual(pr.title, "Add API")
        self.assertEqual(pr.pr_number, "PR-42")
        self.assert_invalid(
            server.PullRequestIn,
            {"task_id": 0, "title": "Add API"},
        )
        self.assert_invalid(
            server.PullRequestIn,
            {"task_id": True, "title": "Add API"},
        )
        self.assert_invalid(
            server.PullRequestIn,
            {"task_id": 1, "title": "Add API", "pr_number": "x" * 41},
        )
        self.assert_invalid(
            server.PullRequestIn,
            {"task_id": 1, "title": "Add API", "created_at": "not-a-timestamp"},
        )

    def test_optional_reviewer_id_must_be_positive(self):
        self.assert_invalid(
            server.PullRequestReviewIn,
            {"review_status": "approved", "reviewer_id": 0},
        )
        self.assert_invalid(
            server.PullRequestReviewIn,
            {"review_status": "approved", "reviewer_id": True},
        )


if __name__ == "__main__":
    unittest.main()
