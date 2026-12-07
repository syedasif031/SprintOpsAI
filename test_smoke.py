"""API integration checks. Run with: python test_smoke.py (uses an isolated temp DB)."""
import asyncio
import io
import os
import secrets
import sqlite3
import tempfile

import httpx
from docx import Document

TEST_DIR = tempfile.mkdtemp(prefix="sprintops-test-")
os.environ["SPRINTOPS_TEST_DB"] = os.path.join(TEST_DIR, "test.db")
os.environ["MODEL_TIMEOUT"] = "0.4"

import server

# ASGITransport does not run the FastAPI lifespan automatically.
server.init_db()


def check(name: str, condition: bool) -> None:
    print(("PASS  " if condition else "FAIL  ") + name, flush=True)
    if not condition:
        raise AssertionError(name)


def make_text_pdf(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = ("BT\n/F1 12 Tf\n72 72 Td\n(" + escaped + ") Tj\nET\n").encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n")
    output.extend(str(xref).encode("ascii") + b"\n%%EOF\n")
    return bytes(output)


async def main() -> None:
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        password = "Aa1-" + secrets.token_urlsafe(12)
        pm = {"username": "pm_alex", "full_name": "Alex Manager", "email": "alex@example.test",
              "password": password, "role": "project_manager"}
        dev = {"username": "dev_sara", "full_name": "Sara Engineer", "email": "sara@example.test",
               "password": password, "role": "developer",
               "expertise": "Python, FastAPI, SQL, HTML, CSS, JavaScript, Testing, API Testing, Pytest"}
        qa = {"username": "qa_lee", "full_name": "Lee QA", "email": "lee@example.test",
              "password": password, "role": "qa_tester", "expertise": "Testing, Pytest, API Testing"}

        # Authentication, data validation, password hashing, session lifecycle and RBAC.
        check("weak password rejected", (await client.post("/api/auth/register", json={**pm, "password": "short"})).status_code == 422)
        check("invalid email rejected", (await client.post("/api/auth/register", json={**pm, "email": "nope"})).status_code == 422)
        check("public administrator registration blocked", (await client.post("/api/auth/register", json={**pm, "role": "admin"})).status_code == 422)
        check("register manager", (await client.post("/api/auth/register", json=pm)).status_code == 201)
        check("register developer", (await client.post("/api/auth/register", json=dev)).status_code == 201)
        check("register QA tester", (await client.post("/api/auth/register", json=qa)).status_code == 201)
        check("duplicate account rejected", (await client.post("/api/auth/register", json=pm)).status_code == 409)

        conn = sqlite3.connect(server.db_path())
        row = conn.execute("SELECT password_hash FROM users WHERE username='pm_alex'").fetchone()
        check("password stored as salted PBKDF2 hash", row[0].startswith("pbkdf2_sha256$") and password not in row[0])
        check("WAL mode enabled", conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
        conn.close()
        db_gen = server.get_db(); app_db = next(db_gen)
        check("foreign key enforcement enabled per application connection", app_db.execute("PRAGMA foreign_keys").fetchone()[0] == 1)
        db_gen.close()

        check("wrong password rejected", (await client.post("/api/auth/login", json={"username": "pm_alex", "password": "wrong"})).status_code == 401)
        login = await client.post("/api/auth/login", json={"username": "pm_alex", "password": password})
        check("login succeeds", login.status_code == 200 and bool(login.json().get("token")))
        pm_headers = {"Authorization": "Bearer " + login.json()["token"]}
        dev_login = await client.post("/api/auth/login", json={"username": "dev_sara", "password": password})
        qa_login = await client.post("/api/auth/login", json={"username": "qa_lee", "password": password})
        dev_headers = {"Authorization": "Bearer " + dev_login.json()["token"]}
        qa_headers = {"Authorization": "Bearer " + qa_login.json()["token"]}
        check("protected route denies missing token", (await client.get("/api/projects")).status_code == 401)
        session_db = sqlite3.connect(server.db_path())
        check("token lookup uses hashed token in database", len(session_db.execute("SELECT token FROM sessions").fetchone()[0]) == 64)
        session_db.close()
        check("current user returns persisted role", (await client.get("/api/auth/me", headers=pm_headers)).json()["role"] == "project_manager")
        check("developer cannot create project", (await client.post("/api/projects", json={"name": "Nope"}, headers=dev_headers)).status_code == 403)
        project_response = await client.post("/api/projects", json={"name": "Shop App", "description": "demo"}, headers=pm_headers)
        check("manager can create project", project_response.status_code == 201)
        project = (await client.get("/api/projects", headers=pm_headers)).json()[0]
        pid = project["id"]
        check("project data is hidden from a non-member", (await client.get(f"/api/projects/{pid}/tasks", headers=dev_headers)).status_code == 404)
        check("manager can add team members", (await client.post(f"/api/projects/{pid}/members", json={"username": "dev_sara"}, headers=pm_headers)).status_code == 201)
        check("manager can add QA members", (await client.post(f"/api/projects/{pid}/members", json={"username": "qa_lee"}, headers=pm_headers)).status_code == 201)
        check("project membership grants scoped access", (await client.get(f"/api/projects/{pid}/tasks", headers=dev_headers)).status_code == 200)
        # FR1 starts with an editable, persisted architecture; FR2-4 run after manager approval.
        short = await client.post(f"/api/projects/{pid}/generate", data={"text": "short"}, headers=pm_headers)
        check("short feature specification rejected", short.status_code == 400)
        response = await client.post(
            f"/api/projects/{pid}/generate",
            data={"text": "Build a Stripe payment checkout flow"},
            headers=pm_headers,
        )
        check("Agent 1 architecture generation succeeds", response.status_code == 200)
        architecture_draft = response.json()
        check("architecture is persisted pending manager approval", architecture_draft["status"] == "pending_review" and architecture_draft["awaiting_approval"])
        check("Agent 1 fallback notice appears when local models are offline", bool(architecture_draft["used_fallback"] and architecture_draft["notice"]))
        check("generated DDL executes in SQLite", server.ddl_is_valid(architecture_draft["architecture"]["ddl"]))
        before_approval = (await client.get(f"/api/projects/{pid}/tasks", headers=pm_headers)).json()
        check("tasks are not generated before architecture approval", before_approval == [])
        stage_logs = (await client.get(f"/api/projects/{pid}/agents", headers=pm_headers)).json()
        check("four logical agent stages persist in dependency order", len(stage_logs) == 4 and stage_logs[0]["status"] == "completed" and all(x["status"] == "queued" for x in stage_logs[1:]))
        check("architecture manager can save reviewed edits", (await client.put(
            f"/api/architectures/{architecture_draft['architecture_id']}",
            json=architecture_draft["architecture"], headers=pm_headers)).status_code == 200)
        invalid_arch = dict(architecture_draft["architecture"])
        invalid_arch["ddl"] = "DROP TABLE users;"
        check("unsafe or invalid architecture SQL is rejected", (await client.put(
            f"/api/architectures/{architecture_draft['architecture_id']}", json=invalid_arch, headers=pm_headers)).status_code == 422)
        approval = await client.post(f"/api/architectures/{architecture_draft['architecture_id']}/approve", headers=pm_headers)
        check("approval runs Agents 2 through 4", approval.status_code == 200)
        plan = approval.json()
        check("task categories and Fibonacci sizes are valid", all(t["role"] in ("Frontend", "Backend", "QA") and t["story_points"] in (1,2,3,5,8) for t in plan["tasks"]))
        check("tasks have acceptance criteria and required skills", all(t["acceptance_criteria"] and t["required_skills"] for t in plan["tasks"]))
        retrieved = (await client.get(f"/api/projects/{pid}/tasks", headers=pm_headers)).json()
        check("approved generated tasks persist and can be retrieved", len(retrieved) >= 3)
        check("Agent 3 automatically assigns tasks on approval",
              plan.get("allocation_summary", {}).get("ai_assigned_count", 0) > 0
              and any(t["assignment_type"] == "ai_assigned" for t in retrieved))
        check("duplicate approval is rejected", (await client.post(f"/api/architectures/{architecture_draft['architecture_id']}/approve", headers=pm_headers)).status_code == 409)

        tasks = (await client.get(f"/api/projects/{pid}/tasks", headers=pm_headers)).json()
        backend_task = next(t for t in tasks if t["role"] == "Backend")
        matches = await client.get(f"/api/tasks/{backend_task['id']}/matches", headers=pm_headers)
        check("skill matching returns cosine ranked candidates", matches.status_code == 200 and matches.json() and matches.json()[0]["compatibility"] > 0)
        check("matching explains skill overlap", "matched:" in matches.json()[0]["explanation"].lower() or "matched skills:" in matches.json()[0]["explanation"].lower())

        frontend_task = next(t for t in tasks if t["role"] == "Frontend")
        frontend_matches = (await client.get(f"/api/tasks/{frontend_task['id']}/matches", headers=pm_headers)).json()
        assign_res = await client.post(
            f"/api/tasks/{frontend_task['id']}/assign", json={"developer_id": frontend_matches[0]["developer_id"]}, headers=pm_headers)
        check("manager can assign a ranked available developer",
              assign_res.status_code == 200 and assign_res.json()["assignment_type"] == "manually_assigned" and assign_res.json()["manual_override"] is True)
        auto_rerun = await client.post(f"/api/projects/{pid}/auto-assign", headers=pm_headers)
        tasks_after_auto = {t["id"]: t for t in (await client.get(f"/api/projects/{pid}/tasks", headers=pm_headers)).json()}
        check("manual assignment override is preserved across AI auto-assign",
              auto_rerun.status_code == 200
              and tasks_after_auto[frontend_task["id"]]["manual_override"] is True
              and tasks_after_auto[frontend_task["id"]]["assignment_type"] == "manually_assigned")
        reset_res = await client.post(f"/api/tasks/{frontend_task['id']}/reset-ai", headers=pm_headers)
        check("manager can return task assignment to AI control",
              reset_res.status_code == 200 and reset_res.json()["status"] in ("ai_assigned", "unassigned"))
        # Re-assign frontend_task explicitly for the developer/QA RBAC checks below
        await client.post(f"/api/tasks/{frontend_task['id']}/assign", json={"developer_id": frontend_matches[0]["developer_id"]}, headers=pm_headers)

        # Kanban validates transitions and persists updates.
        qa_task = next(t for t in tasks if t["role"] == "QA")
        invalid_move = await client.patch(f"/api/tasks/{qa_task['id']}", json={"status": "done"}, headers=pm_headers)
        check("invalid Kanban transition rejected", invalid_move.status_code == 409)
        check("To Do -> In Progress transition saved", (await client.patch(f"/api/tasks/{qa_task['id']}", json={"status": "in_progress"}, headers=pm_headers)).status_code == 200)
        check("In Progress -> To Do transition saved", (await client.patch(f"/api/tasks/{qa_task['id']}", json={"status": "todo"}, headers=pm_headers)).status_code == 200)
        check("developer may update only assigned task", (await client.patch(f"/api/tasks/{frontend_task['id']}", json={"status":"in_progress"}, headers=dev_headers)).status_code == 200)
        check("QA cannot edit a task assigned to someone else", (await client.patch(f"/api/tasks/{frontend_task['id']}", json={"status":"todo"}, headers=qa_headers)).status_code == 403)

        # DOCX extraction and safe file validation.
        buf = io.BytesIO(); document = Document(); document.add_paragraph("The system must allow users to book appointments and receive email reminders."); document.save(buf)
        uploaded = await client.post(f"/api/projects/{pid}/generate", files={"file": ("req.docx", buf.getvalue(), "application/octet-stream")}, headers=pm_headers)
        check("DOCX text is extracted into a saved architecture draft", uploaded.status_code == 200 and uploaded.json()["status"] == "pending_review")
        uploaded_plan = await client.post(f"/api/architectures/{uploaded.json()['architecture_id']}/approve", headers=pm_headers)
        check("DOCX requirements flow through approval into sprint tasks", uploaded_plan.status_code == 200 and any("Booking" in t["title"] for t in uploaded_plan.json()["tasks"]))
        check("unsupported text upload rejected", (await client.post(f"/api/projects/{pid}/generate", files={"file": ("a.txt", b"hello hello hello hello", "text/plain")}, headers=pm_headers)).status_code == 400)
        check("malformed PDF rejected", (await client.post(f"/api/projects/{pid}/generate", files={"file": ("a.pdf", b"not pdf", "application/pdf")}, headers=pm_headers)).status_code == 400)
        check("oversized upload rejected", (await client.post(f"/api/projects/{pid}/generate", files={"file": ("a.pdf", b"%PDF" + b"0" * (10 * 1024 * 1024), "application/pdf")}, headers=pm_headers)).status_code == 413)

        # Use the first sprint for exact observable risk and remediation behavior.
        current_agents = (await client.get(f"/api/projects/{pid}/agents", headers=pm_headers)).json()
        check("live agent log endpoint reports four completed stages", len(current_agents) == 4)
        check("agent states are persisted as completed", all(x["status"] == "completed" for x in (await client.get(f"/api/projects/{pid}/agents", headers=pm_headers)).json()))
        # Second generation exists only to exercise upload extraction; risk demo selects the largest open task.
        stall = await client.post(f"/api/projects/{pid}/simulate-stall", headers=pm_headers)
        check("demo PR creates a measured risk alert", stall.status_code == 201 and stall.json()["risk_score"] > 70)
        pr_rows = (await client.get(f"/api/projects/{pid}/pull-requests", headers=pm_headers)).json()
        check("PR creation and 48-hour waiting duration are stored", pr_rows and pr_rows[0]["hours_waiting"] > 48 and pr_rows[0]["is_demo"] == 1)
        risk = await client.get(f"/api/projects/{pid}/risk/latest", headers=pm_headers)
        check("risk factors show the formula inputs", risk.json()["high_risk"] and risk.json()["factors"]["stalled_pr_count"] == 1)
        alert = (await client.get(f"/api/projects/{pid}/risk-alerts", headers=pm_headers)).json()[0]
        check("developer cannot remediate", (await client.post(f"/api/risk-alerts/{alert['id']}/remediate", headers=dev_headers)).status_code == 403)
        remediation = await client.post(f"/api/risk-alerts/{alert['id']}/remediate", headers=pm_headers)
        result = remediation.json()
        check("remediation recalculates risk from 85 to 25", remediation.status_code == 200 and result["risk_before"] == 85 and result["risk_after"] == 25)
        task_rows = {t["id"]: t for t in (await client.get(f"/api/projects/{pid}/tasks", headers=pm_headers)).json()}
        check("remediation reassigns to the best available developer", task_rows[result["task_id"]]["assignee"] == "dev_sara")
        check("oversized ticket splits into valid Fibonacci parts", task_rows[result["task_id"]]["story_points"] == 3 and task_rows[result["new_task_id"]]["story_points"] == 5)
        check("second remediation is rejected", (await client.post(f"/api/risk-alerts/{alert['id']}/remediate", headers=pm_headers)).status_code == 409)
        bug = await client.post(f"/api/tasks/{qa_task['id']}/bugs", json={"title":"Checkout validation edge case","description":"Enter an invalid card number and submit the form."}, headers=qa_headers)
        check("QA bug report is persisted against its task", bug.status_code == 201 and bug.json()["task_id"] == qa_task["id"])
        bug_rows = await client.get(f"/api/tasks/{qa_task['id']}/bugs", headers=pm_headers)
        check("project manager can retrieve persisted task bug reports", bug_rows.status_code == 200 and len(bug_rows.json()) == 1)
        check("unknown task bug report is rejected", (await client.post(f"/api/tasks/999999/bugs", json={"title":"Bug report","description":"Steps to reproduce"}, headers=dev_headers)).status_code == 404)

        # Review workflow and release notes use only completed, persisted tasks.
        small_task = next(t for t in task_rows.values() if t["status"] == "todo")
        await client.patch(f"/api/tasks/{small_task['id']}", json={"status":"in_progress"}, headers=pm_headers)
        pr_response = await client.post(f"/api/projects/{pid}/pull-requests", json={"task_id":small_task["id"],"title":"Implement and verify feature"}, headers=pm_headers)
        check("normal PR record creates without a stalled warning", pr_response.status_code == 201 and pr_response.json()["risk"]["factors"]["stalled_pr_count"] == 0)
        pr_id = pr_response.json()["id"]
        check("review status update records completion", (await client.patch(f"/api/pull-requests/{pr_id}/review", json={"review_status":"approved"}, headers=pm_headers)).status_code == 200)
        await client.patch(f"/api/tasks/{small_task['id']}", json={"status":"in_review"}, headers=pm_headers)
        await client.patch(f"/api/tasks/{small_task['id']}", json={"status":"done"}, headers=pm_headers)
        notes = await client.post(f"/api/projects/{pid}/release-notes", json={"sprint_id": plan["sprint_id"]}, headers=pm_headers)
        check("release notes summarize completed tasks and persist", notes.status_code == 201 and "## Delivered" in notes.json()["content"])
        check("release notes Markdown download works", (await client.get(f"/api/release-notes/{notes.json()['id']}/download", headers=pm_headers)).status_code == 200)

        srs = await client.get(f"/api/projects/{pid}/srs", headers=pm_headers)
        check("generated SRS markdown download works", bool(srs.json()) and (await client.get(f"/api/srs/{srs.json()[0]['id']}/download", headers=pm_headers)).status_code == 200)
        srs_pdf = await client.get(f"/api/srs/{srs.json()[0]['id']}/download.pdf", headers=pm_headers)
        check("generated SRS PDF download works", srs_pdf.status_code == 200 and srs_pdf.content.startswith(b"%PDF"))

        summary = (await client.get("/api/db/summary", headers=pm_headers)).json()
        required_tables = ("feature_specifications","generated_architectures","developer_profiles","developer_skills","task_assignments","task_matches","pull_requests","risk_assessments","remediation_activities","agent_execution_logs","release_notes","project_members","task_bugs")
        check("database contains rows for major workflow records", all(summary[name] > 0 for name in required_tables))
        check("logout invalidates session token", (await client.post("/api/auth/logout", headers=pm_headers)).status_code == 200 and (await client.get("/api/auth/me", headers=pm_headers)).status_code == 401)

        # Administrator provisioning remains explicit; there is no public admin self-registration.
        admin_password = "Admin1-" + secrets.token_urlsafe(12)
        conn = sqlite3.connect(server.db_path())
        conn.execute("INSERT INTO users(username,email,password_hash,full_name,role,created_at) VALUES(?,?,?,?,?,?)",
                     ("admin_root", "admin@example.test", server.hash_password(admin_password), "Test Administrator", "admin", server.now_iso()))
        admin_id = conn.execute("SELECT id FROM users WHERE username='admin_root'").fetchone()[0]
        conn.commit(); conn.close()
        admin_login = await client.post("/api/auth/login", json={"username":"admin_root","password":admin_password})
        admin_headers = {"Authorization":"Bearer "+admin_login.json()["token"]}
        check("admin can inspect user roles", (await client.get("/api/users", headers=admin_headers)).status_code == 200)
        check("admin can update user role", (await client.patch(f"/api/users/{qa_login.json()['user']['id']}/role", json={"role":"developer"}, headers=admin_headers)).status_code == 200)
        check("last administrator cannot be demoted", (await client.patch(f"/api/users/{admin_id}/role", json={"role":"developer"}, headers=admin_headers)).status_code == 409)

        health = await client.get("/api/health")
        check("public health endpoint responds with exactly four logical agents",
              health.status_code == 200 and len(health.json()["agents"]) == 4)
        check("single lightweight model mode is active with qwen2.5:0.5b",
              health.json().get("single_model_mode") is True and health.json().get("default_model") == "qwen2.5:0.5b")
        check("Agent 3 health groups embeddings and rationale as one logical agent",
              len(health.json()["agents"][2]["models"]) == 2)
        check("frontend shell and static assets serve cleanly",
              (await client.get("/")).status_code == 200
              and (await client.get("/styles.css")).status_code == 200
              and (await client.get("/app.js")).status_code == 200)
        alloc_sum = await client.get(f"/api/projects/{pid}/allocation-summary", headers=admin_headers)
        act_feed = await client.get(f"/api/projects/{pid}/activity", headers=admin_headers)
        check("allocation summary and activity endpoints respond",
              alloc_sum.status_code == 200 and alloc_sum.json()["total_tasks"] > 0 and act_feed.status_code == 200 and len(act_feed.json()) > 0)

        pdf_text = "The system must let customers reserve a table and receive confirmation."
        pdf_upload = await client.post(
            f"/api/projects/{pid}/generate",
            files={"file": ("requirements.pdf", make_text_pdf(pdf_text), "application/pdf")},
            headers=admin_headers,
        )
        check("text-based PDF intake creates an architecture draft",
              pdf_upload.status_code == 200 and pdf_upload.json()["status"] == "pending_review")
        latest_arch = (await client.get(f"/api/projects/{pid}/architectures/latest", headers=admin_headers)).json()
        check("PDF text is extracted into the persisted requirement",
              "reserve a table" in latest_arch["specification_text"].lower())

    print("\nAll API integration checks passed.", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
