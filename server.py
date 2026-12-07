"""SprintOps AI - backend (FastAPI + SQLite, WAL mode).

Implements:
  FR8   User Login & Security  (registration, login, validation, hashed passwords, roles)
  FR1   Spec-to-Architecture Generator (typed text and/or DOCX/PDF upload)
  FR10  Automatic Fallback Engine (rule-based templates when AI models are offline)
  FR5   Automated Remediation (one-click fix for a stalled pull request)
"""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictInt, field_validator

BASE_DIR = Path(__file__).resolve().parent
try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass


def _find_frontend_dir() -> Path:
    configured = os.environ.get("SPRINTOPS_FRONTEND_DIR")
    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
        return candidate.resolve()

    # Discover the shipped static directory, while supporting layouts that use
    # a frontend/ folder or nest this backend below the project root.
    for parent in (BASE_DIR, *BASE_DIR.parents):
        for name in ("static", "frontend"):
            candidate = parent / name
            if candidate.is_dir():
                return candidate
    return BASE_DIR / "static"


FRONTEND_DIR = _find_frontend_dir()

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
SESSION_HOURS = 24
PBKDF2_ITERS = 200_000
MAX_UPLOAD_BYTES = 10 * 1024 * 1024          # SRS: max 10 MB
MIN_PROMPT_CHARS = 20                         # SRS: combined prompt >= 20 chars
MAX_PROMPT_CHARS = 20_000
MODEL_TIMEOUT = float(os.environ.get("MODEL_TIMEOUT", "20"))
FIB = (1, 2, 3, 5, 8, 13)
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SECONDS = 300
SPLIT_MAP = {13: (5, 8), 8: (3, 5), 5: (2, 3)}  # story points -> (kept, new part)

# Unified lightweight model configuration for low-spec laptops (single model on standard Ollama port)
DEFAULT_MODEL = os.environ.get("SPRINTOPS_MODEL", "qwen2.5:0.5b")
DEFAULT_PORT = int(os.environ.get("SPRINTOPS_PORT", "11434"))

# All 4 agents default to the single lightweight model on the single port.
# Individual overrides are still supported via env if needed.
ARCH_MODEL = (os.environ.get("SPRINTOPS_ARCH_MODEL", DEFAULT_MODEL), int(os.environ.get("SPRINTOPS_ARCH_PORT", str(DEFAULT_PORT))))
TASK_MODEL = (os.environ.get("SPRINTOPS_TASK_MODEL", DEFAULT_MODEL), int(os.environ.get("SPRINTOPS_TASK_PORT", str(DEFAULT_PORT))))
EMBED_MODEL = (os.environ.get("SPRINTOPS_EMBED_MODEL", DEFAULT_MODEL), int(os.environ.get("SPRINTOPS_EMBED_PORT", str(DEFAULT_PORT))))
MATCH_MODEL = (os.environ.get("SPRINTOPS_MATCH_MODEL", DEFAULT_MODEL), int(os.environ.get("SPRINTOPS_MATCH_PORT", str(DEFAULT_PORT))))
RISK_MODEL = (os.environ.get("SPRINTOPS_RISK_MODEL", DEFAULT_MODEL), int(os.environ.get("SPRINTOPS_RISK_PORT", str(DEFAULT_PORT))))

REGISTERABLE_ROLES = ("project_manager", "developer", "qa_tester")
ALL_ROLES = REGISTERABLE_ROLES + ("admin",)
TABLES = (
    "users", "sessions", "projects", "project_members", "feature_specifications",
    "generated_architectures", "srs_documents", "sprints", "tasks", "task_requirements",
    "developer_profiles", "developer_skills",
    "task_assignments", "task_matches", "pull_requests", "risk_assessments",
    "risk_alerts", "remediation_activities", "agent_execution_logs", "release_notes",
    "task_activity", "task_bugs",
)


def db_path() -> str:
    # Keep test databases independent from the application's production path.
    return (
        os.environ.get("SPRINTOPS_TEST_DB")
        or os.environ.get("SPRINTOPS_DB", str(BASE_DIR / "sprintops.db"))
    )


def _ensure_db_parent(path: str) -> None:
    if path != ":memory:":
        Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('admin','project_manager','developer','qa_tester')),
    expertise TEXT,
    avatar_initials TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    owner_id INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_members (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(project_id, user_id)
);
CREATE TABLE IF NOT EXISTS srs_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    specification_id INTEGER REFERENCES feature_specifications(id) ON DELETE SET NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    sprint_count INTEGER NOT NULL DEFAULT 1,
    sprint_duration_days INTEGER NOT NULL DEFAULT 14,
    created_at TEXT NOT NULL,
    approved_at TEXT
);
CREATE TABLE IF NOT EXISTS sprints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    specification_id INTEGER REFERENCES feature_specifications(id) ON DELETE SET NULL,
    sprint_number INTEGER NOT NULL,
    name TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    duration_days INTEGER NOT NULL DEFAULT 14,
    status TEXT NOT NULL DEFAULT 'planned'
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sprint_id INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT,
    role TEXT NOT NULL CHECK (role IN ('Frontend','Backend','QA')),
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo','in_progress','in_review','done')),
    story_points INTEGER NOT NULL CHECK (story_points IN (1,2,3,5,8,13)),
    acceptance_criteria TEXT,
    assigned_to INTEGER REFERENCES users(id),
    match_score REAL,
    required_skills TEXT NOT NULL DEFAULT '[]',
    assignment_type TEXT NOT NULL DEFAULT 'unassigned',
    manual_override INTEGER NOT NULL DEFAULT 0,
    assignment_explanation TEXT,
    ai_recommended_developer_id INTEGER REFERENCES users(id),
    ai_recommended_score REAL
);
CREATE TABLE IF NOT EXISTS feature_specifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    submitted_by INTEGER NOT NULL REFERENCES users(id),
    content TEXT NOT NULL,
    source_filename TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generated_architectures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    specification_id INTEGER NOT NULL REFERENCES feature_specifications(id) ON DELETE CASCADE,
    architecture_json TEXT NOT NULL,
    used_fallback INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('pending_review','approved')),
    approved_by INTEGER REFERENCES users(id),
    approved_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS developer_profiles (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    github_username TEXT,
    experience_years INTEGER NOT NULL DEFAULT 0 CHECK (experience_years >= 0),
    availability TEXT NOT NULL DEFAULT 'available' CHECK (availability IN ('available','busy','unavailable')),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS developer_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES developer_profiles(user_id) ON DELETE CASCADE,
    skill TEXT NOT NULL,
    proficiency INTEGER NOT NULL DEFAULT 3 CHECK (proficiency BETWEEN 1 AND 5),
    source TEXT NOT NULL DEFAULT 'manual',
    evidence TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, skill)
);
CREATE TABLE IF NOT EXISTS task_requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    skill TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1 CHECK (weight > 0),
    UNIQUE(task_id, skill)
);
CREATE TABLE IF NOT EXISTS task_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    developer_id INTEGER NOT NULL REFERENCES users(id),
    match_score REAL,
    explanation TEXT NOT NULL,
    assigned_by INTEGER REFERENCES users(id),
    current INTEGER NOT NULL DEFAULT 1 CHECK (current IN (0,1)),
    assignment_method TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    developer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    compatibility REAL NOT NULL CHECK (compatibility BETWEEN 0 AND 100),
    explanation TEXT NOT NULL,
    ranked_at TEXT NOT NULL,
    UNIQUE(task_id, developer_id)
);
CREATE TABLE IF NOT EXISTS pull_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sprint_id INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    pr_number TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','merged','closed')),
    review_status TEXT NOT NULL DEFAULT 'pending' CHECK (review_status IN ('pending','in_review','approved','changes_requested')),
    created_at TEXT NOT NULL,
    review_assigned_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewer_id INTEGER REFERENCES users(id),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0,1)),
    UNIQUE(project_id, pr_number)
);
CREATE TABLE IF NOT EXISTS risk_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sprint_id INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id),
    pull_request_id INTEGER REFERENCES pull_requests(id) ON DELETE SET NULL,
    risk_score INTEGER NOT NULL,
    bottleneck_entity TEXT NOT NULL,
    remediation_action TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved'))
);
CREATE TABLE IF NOT EXISTS risk_assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sprint_id INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
    risk_score INTEGER NOT NULL CHECK (risk_score BETWEEN 0 AND 100),
    factors_json TEXT NOT NULL,
    risk_source TEXT NOT NULL DEFAULT 'rule',
    assessed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS remediation_activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_alert_id INTEGER NOT NULL REFERENCES risk_alerts(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id),
    actor_user_id INTEGER NOT NULL REFERENCES users(id),
    action_type TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_execution_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    specification_id INTEGER REFERENCES feature_specifications(id) ON DELETE SET NULL,
    agent_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','running','completed','failed')),
    progress INTEGER NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    message TEXT NOT NULL,
    error TEXT,
    used_fallback INTEGER NOT NULL DEFAULT 0 CHECK (used_fallback IN (0,1)),
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS release_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sprint_id INTEGER REFERENCES sprints(id) ON DELETE SET NULL,
    content TEXT NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    actor_user_id INTEGER NOT NULL REFERENCES users(id),
    old_status TEXT,
    new_status TEXT,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_bugs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    reporter_user_id INTEGER NOT NULL REFERENCES users(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved')),
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_sprint_status ON tasks(sprint_id, status);
CREATE INDEX IF NOT EXISTS idx_pr_project_review ON pull_requests(project_id, state, review_status);
CREATE INDEX IF NOT EXISTS idx_agents_project_status ON agent_execution_logs(project_id, status, id);
CREATE INDEX IF NOT EXISTS idx_task_matches_task ON task_matches(task_id, compatibility DESC);
CREATE INDEX IF NOT EXISTS idx_task_bugs_task_status ON task_bugs(task_id, status);
"""


def init_db() -> None:
    path = db_path()
    _ensure_db_parent(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        # Safe additive migrations for databases created by earlier development builds.
        migrations = {
            "users": {"full_name": "TEXT NOT NULL DEFAULT ''"},
            "srs_documents": {"specification_id": "INTEGER REFERENCES feature_specifications(id) ON DELETE SET NULL"},
            "sprints": {"specification_id": "INTEGER REFERENCES feature_specifications(id) ON DELETE SET NULL"},
            "tasks": {
                "required_skills": "TEXT NOT NULL DEFAULT '[]'",
                "assignment_type": "TEXT NOT NULL DEFAULT 'unassigned'",
                "manual_override": "INTEGER NOT NULL DEFAULT 0",
                "assignment_explanation": "TEXT",
                "ai_recommended_developer_id": "INTEGER REFERENCES users(id)",
                "ai_recommended_score": "REAL",
            },
            "task_assignments": {
                "assignment_method": "TEXT NOT NULL DEFAULT 'manual'",
            },
            "generated_architectures": {
                "status": "TEXT NOT NULL DEFAULT 'approved'",
                "approved_by": "INTEGER REFERENCES users(id)",
                "approved_at": "TEXT",
            },
            "risk_alerts": {"pull_request_id": "INTEGER REFERENCES pull_requests(id) ON DELETE SET NULL"},
            "risk_assessments": {"risk_source": "TEXT NOT NULL DEFAULT 'rule'"},
            "developer_profiles": {"github_username": "TEXT"},
            "developer_skills": {"evidence": "TEXT"},
        }
        for table, columns in migrations.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        # SQLite cannot change a CHECK constraint in place. Rebuild the tasks
        # table once so older databases can accept 13-point estimates while
        # retaining the task-assignment columns used by this backend.
        task_schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        if task_schema and not re.search(
            r"story_points\s+IN\s*\([^)]*\b13\b",
            task_schema["sql"] or "",
            re.IGNORECASE,
        ):
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE tasks_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        sprint_id INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
                        title TEXT NOT NULL,
                        description TEXT,
                        role TEXT NOT NULL CHECK (role IN ('Frontend','Backend','QA')),
                        status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo','in_progress','in_review','done')),
                        story_points INTEGER NOT NULL CHECK (story_points IN (1,2,3,5,8,13)),
                        acceptance_criteria TEXT,
                        assigned_to INTEGER REFERENCES users(id),
                        match_score REAL,
                        required_skills TEXT NOT NULL DEFAULT '[]',
                        assignment_type TEXT NOT NULL DEFAULT 'unassigned',
                        manual_override INTEGER NOT NULL DEFAULT 0,
                        assignment_explanation TEXT,
                        ai_recommended_developer_id INTEGER REFERENCES users(id),
                        ai_recommended_score REAL
                    )
                """)
                conn.execute(
                    "INSERT INTO tasks_new(id,sprint_id,title,description,role,status,story_points,"
                    "acceptance_criteria,assigned_to,match_score,required_skills,assignment_type,"
                    "manual_override,assignment_explanation,ai_recommended_developer_id,ai_recommended_score) "
                    "SELECT id,sprint_id,title,description,role,status,story_points,acceptance_criteria,"
                    "assigned_to,match_score,COALESCE(required_skills,'[]'),"
                    "COALESCE(assignment_type,'unassigned'),COALESCE(manual_override,0),"
                    "assignment_explanation,ai_recommended_developer_id,ai_recommended_score FROM tasks"
                )
                conn.execute("DROP TABLE tasks")
                conn.execute("ALTER TABLE tasks_new RENAME TO tasks")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tasks_sprint_status ON tasks(sprint_id,status)"
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")

        # Use case-insensitive identity matching for login. Older databases may
        # contain case variants, so only add each unique index when it is safe.
        if not conn.execute(
            "SELECT 1 FROM users GROUP BY username COLLATE NOCASE HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone():
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_nocase ON users(username COLLATE NOCASE)")
        if not conn.execute(
            "SELECT 1 FROM users GROUP BY email COLLATE NOCASE HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone():
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_nocase ON users(email COLLATE NOCASE)")
        conn.execute("UPDATE users SET full_name = username WHERE full_name = ''")
        conn.execute(
            "UPDATE tasks SET assignment_type='manually_assigned', manual_override=1 "
            "WHERE assigned_to IS NOT NULL AND assignment_type='unassigned'"
        )
        conn.execute(
            "INSERT OR IGNORE INTO project_members(project_id,user_id,added_by,created_at) "
            "SELECT id,owner_id,owner_id,updated_at FROM projects"
        )
        conn.execute(
            "INSERT OR IGNORE INTO project_members(project_id,user_id,added_by,created_at) "
            "SELECT DISTINCT s.project_id,t.assigned_to,NULL,? FROM tasks t "
            "JOIN sprints s ON s.id=t.sprint_id WHERE t.assigned_to IS NOT NULL",
            (now_iso(),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO developer_profiles(user_id,full_name,experience_years,availability,updated_at) "
            "SELECT id,COALESCE(NULLIF(full_name,''),username),0,'available',created_at FROM users "
            "WHERE role IN ('developer','qa_tester')"
        )
        for profile in conn.execute("SELECT id,expertise FROM users WHERE role IN ('developer','qa_tester')").fetchall():
            for skill in sorted({" ".join(s.split()).lower() for s in re.split(r"[,;\n]+", profile["expertise"] or "") if s.strip()})[:40]:
                conn.execute(
                    "INSERT OR IGNORE INTO developer_skills(user_id,skill,proficiency,source,created_at) VALUES(?,?,3,'manual',?)",
                    (profile["id"], skill, now_iso()),
                )
        conn.commit()
    finally:
        conn.close()


def get_db():
    path = db_path()
    _ensure_db_parent(path)
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------
# Password handling (never store plain text; no hardcoded credentials)
# ----------------------------------------------------------------------------
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS)
    return f"pbkdf2_sha256${PBKDF2_ITERS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iters, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


DUMMY_HASH = hash_password(secrets.token_urlsafe(16))  # equalises timing for unknown users

# ----------------------------------------------------------------------------
# Request models with validation (Pydantic = input sanitising)
# ----------------------------------------------------------------------------
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,30}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class RegisterIn(BaseModel):
    username: str
    email: str
    password: str
    role: str = "developer"
    expertise: Optional[str] = None
    full_name: Optional[str] = None

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = v.strip()
        if not USERNAME_RE.match(v):
            raise ValueError("must be 3-30 characters: letters, numbers and underscore only")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if len(v) > 254 or not EMAIL_RE.match(v):
            raise ValueError("is not a valid email address")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        if not 8 <= len(v) <= 128:
            raise ValueError("must be 8-128 characters long")
        if not re.search(r"[A-Za-z]", v) or not re.search(r"\d", v):
            raise ValueError("must contain at least one letter and one number")
        return v

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        if v not in REGISTERABLE_ROLES:
            raise ValueError("must be one of: " + ", ".join(REGISTERABLE_ROLES))
        return v

    @field_validator("expertise")
    @classmethod
    def _expertise(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()[:200]
        return v or None

    @field_validator("full_name")
    @classmethod
    def _full_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = " ".join(v.split())
        if not v or len(v) > 120:
            raise ValueError("must be 1-120 characters")
        return v


class LoginIn(BaseModel):
    username: str  # username or email
    password: str

    @field_validator("username")
    @classmethod
    def _u(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 254:
            raise ValueError("is required")
        return v

    @field_validator("password")
    @classmethod
    def _p(cls, v: str) -> str:
        if not v or len(v) > 128:
            raise ValueError("is required")
        return v


class ProjectIn(BaseModel):
    name: str
    description: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not 3 <= len(v) <= 100:
            raise ValueError("must be 3-100 characters")
        return v

    @field_validator("description")
    @classmethod
    def _desc(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if len(v) > 1000:
            raise ValueError("must be at most 1000 characters")
        return v or None


class ProjectMemberIn(BaseModel):
    username: str

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        value = value.strip()
        if not USERNAME_RE.fullmatch(value):
            raise ValueError("must be a valid team username")
        return value


class ArchitectureUpdateIn(BaseModel):
    ddl: str
    endpoints: list[dict]
    mermaid: str

    @field_validator("ddl")
    @classmethod
    def _ddl(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 30000 or not ddl_is_valid(value):
            raise ValueError("must contain valid CREATE TABLE/INDEX SQL within the size limit")
        return value

    @field_validator("endpoints")
    @classmethod
    def _endpoints(cls, values: list[dict]) -> list[dict]:
        if not 1 <= len(values) <= 30:
            raise ValueError("must contain 1-30 endpoint descriptions")
        cleaned = []
        for item in values:
            method = str(item.get("method", "")).strip().upper()
            path = str(item.get("path", "")).strip()
            summary = str(item.get("summary", "")).strip()[:300]
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not path.startswith("/") or len(path) > 250:
                raise ValueError("each endpoint requires a supported method and absolute API path")
            cleaned.append({"method": method, "path": path, "summary": summary})
        return cleaned

    @field_validator("mermaid")
    @classmethod
    def _mermaid(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 20000 or not value.startswith(("flowchart", "graph")):
            raise ValueError("must be a Mermaid flowchart within the size limit")
        return value


class BugReportIn(BaseModel):
    title: str
    description: str

    @field_validator("title")
    @classmethod
    def _bug_title(cls, value: str) -> str:
        value = value.strip()
        if not 3 <= len(value) <= 160:
            raise ValueError("must be 3-160 characters")
        return value

    @field_validator("description")
    @classmethod
    def _bug_description(cls, value: str) -> str:
        value = value.strip()
        if not 5 <= len(value) <= 4000:
            raise ValueError("must be 5-4000 characters")
        return value


class DeveloperProfileIn(BaseModel):
    full_name: str
    github_username: Optional[str] = None
    experience_years: int = 0
    availability: str = "available"
    skills: list[str] = []

    @field_validator("full_name")
    @classmethod
    def _profile_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not 1 <= len(value) <= 120:
            raise ValueError("must be 1-120 characters")
        return value

    @field_validator("github_username")
    @classmethod
    def _github_username(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip().lstrip("@")
        if not value:
            return None
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", value):
            raise ValueError("must be a valid GitHub username")
        return value

    @field_validator("experience_years")
    @classmethod
    def _experience(cls, value: int) -> int:
        if not 0 <= value <= 60:
            raise ValueError("must be between 0 and 60")
        return value

    @field_validator("availability")
    @classmethod
    def _availability(cls, value: str) -> str:
        if value not in ("available", "busy", "unavailable"):
            raise ValueError("must be available, busy, or unavailable")
        return value

    @field_validator("skills")
    @classmethod
    def _skills(cls, values: list[str]) -> list[str]:
        if len(values) > 40:
            raise ValueError("must contain at most 40 skills")
        cleaned = []
        for value in values:
            skill = " ".join(value.split()).lower()
            if len(skill) > 50:
                raise ValueError("each skill must be at most 50 characters")
            if skill and skill not in cleaned:
                cleaned.append(skill)
        return cleaned


class GithubSkillSyncIn(BaseModel):
    github_username: str

    @field_validator("github_username")
    @classmethod
    def _github_username(cls, value: str) -> str:
        value = value.strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", value):
            raise ValueError("must be a valid GitHub username")
        return value

class TaskUpdateIn(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    story_points: Optional[StrictInt] = None
    acceptance_criteria: Optional[str] = None
    required_skills: Optional[list[str]] = None

    @field_validator("title")
    @classmethod
    def _title(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            raise ValueError("must not be empty")
        value = value.strip()
        if not 1 <= len(value) <= 200:
            raise ValueError("must be 1-200 characters")
        return value

    @field_validator("description", "acceptance_criteria")
    @classmethod
    def _task_text(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and len(value) > 4000:
            raise ValueError("must be at most 4000 characters")
        return value.strip() if value is not None else None

    @field_validator("role")
    @classmethod
    def _role(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value not in ("Frontend", "Backend", "QA"):
            raise ValueError("must be Frontend, Backend or QA")
        return value

    @field_validator("status")
    @classmethod
    def _status(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value not in ("todo", "in_progress", "in_review", "done"):
            raise ValueError("is not a valid task status")
        return value

    @field_validator("story_points")
    @classmethod
    def _story_points(cls, value: Optional[int]) -> Optional[int]:
        if value is None or isinstance(value, bool) or value not in FIB:
            raise ValueError("must be 1, 2, 3, 5, 8, or 13")
        return value

    @field_validator("required_skills")
    @classmethod
    def _required_skills(cls, values: Optional[list[str]]) -> Optional[list[str]]:
        if values is None:
            raise ValueError("must be a list of at most 20 skills")
        if len(values) > 20:
            raise ValueError("must contain at most 20 skills")
        for value in values:
            if len(value.strip()) > 50:
                raise ValueError("each skill must be at most 50 characters")
        return [value.strip() for value in values]


class PullRequestIn(BaseModel):
    task_id: StrictInt
    title: str
    pr_number: Optional[str] = None
    created_at: Optional[str] = None

    @field_validator("title")
    @classmethod
    def _pr_title(cls, value: str) -> str:
        value = value.strip()
        if not 3 <= len(value) <= 200:
            raise ValueError("must be 3-200 characters")
        return value

    @field_validator("task_id")
    @classmethod
    def _task_id(cls, value: int) -> int:
        if isinstance(value, bool) or value <= 0:
            raise ValueError("must be a positive ID")
        return value

    @field_validator("pr_number")
    @classmethod
    def _pr_number(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if len(value) > 40:
            raise ValueError("must be at most 40 characters")
        return value or None

    @field_validator("created_at")
    @classmethod
    def _created_at(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("must be an ISO 8601 timestamp")
        return value


class TaskAssignIn(BaseModel):
    developer_id: StrictInt

    @field_validator("developer_id")
    @classmethod
    def _developer_id(cls, value: int) -> int:
        if isinstance(value, bool) or value <= 0:
            raise ValueError("must be a positive ID")
        return value


class PullRequestReviewIn(BaseModel):
    review_status: str
    reviewer_id: Optional[StrictInt] = None

    @field_validator("review_status")
    @classmethod
    def _review_status(cls, value: str) -> str:
        if value not in ("pending", "in_review", "approved", "changes_requested"):
            raise ValueError("invalid review status")
        return value

    @field_validator("reviewer_id")
    @classmethod
    def _reviewer_id(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and (isinstance(value, bool) or value <= 0):
            raise ValueError("must be a positive ID")
        return value


class ReleaseNotesIn(BaseModel):
    sprint_id: Optional[StrictInt] = None

    @field_validator("sprint_id")
    @classmethod
    def _sprint_id(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and (isinstance(value, bool) or value <= 0):
            raise ValueError("must be a positive ID")
        return value


class UserRoleIn(BaseModel):
    role: str

    @field_validator("role")
    @classmethod
    def _user_role(cls, value: str) -> str:
        if value not in ALL_ROLES:
            raise ValueError("invalid role")
        return value


# ----------------------------------------------------------------------------
# App + auth dependencies
# ----------------------------------------------------------------------------
@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="SprintOps AI", lifespan=_app_lifespan)

# Local development: allow the page to call the API even if it was opened from
# another local origin (file://, VS Code Live Server, etc.). Tokens travel in the
# Authorization header, not cookies, so this does not expose sessions.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request, exc: RequestValidationError):
    msgs = []
    for e in exc.errors():
        field = ".".join(str(x) for x in e["loc"] if x not in ("body", "query", "form"))
        msg = str(e["msg"]).removeprefix("Value error, ")
        msgs.append(f"{field} {msg}" if field else msg)
    return JSONResponse(status_code=422, content={"detail": "; ".join(msgs)})


_FAILS: dict = {}


def _check_lockout(key: str) -> None:
    now = time.time()
    recent = [t for t in _FAILS.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    _FAILS[key] = recent
    if len(recent) >= LOGIN_MAX_FAILS:
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")


def _public_user(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "full_name": row["full_name"] if "full_name" in row.keys() else row["username"],
        "email": row["email"],
        "role": row["role"],
        "expertise": row["expertise"],
        "avatar_initials": row["avatar_initials"],
    }


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_skill_list(value: Optional[str]) -> list[str]:
    return sorted({" ".join(s.split()).lower() for s in re.split(r"[,;\n]+", value or "") if s.strip()})[:40]


def save_profile(db, user_id: int, full_name: str, experience_years: int = 0,
                 availability: str = "available", skills: Optional[list[str]] = None,
                 github_username: Optional[str] = None) -> None:
    ts = now_iso()
    db.execute(
        "INSERT INTO developer_profiles(user_id,full_name,github_username,experience_years,availability,updated_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET full_name=excluded.full_name, "
        "github_username=COALESCE(excluded.github_username,developer_profiles.github_username), "
        "experience_years=excluded.experience_years, availability=excluded.availability, updated_at=excluded.updated_at",
        (user_id, full_name, github_username, experience_years, availability, ts),
    )
    if skills is not None:
        # Manual profile edits must not erase separately imported GitHub evidence.
        db.execute("DELETE FROM developer_skills WHERE user_id=? AND source='manual'", (user_id,))
        for skill in skills:
            db.execute(
                "INSERT OR IGNORE INTO developer_skills(user_id,skill,proficiency,source,evidence,created_at) VALUES(?,?,?,?,?,?)",
                (user_id, skill, 3, "manual", "", ts),
            )

def current_user(authorization: Optional[str] = Header(None), db=Depends(get_db)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header.")
    token = authorization[7:].strip()
    digest = token_digest(token)
    row = db.execute(
        "SELECT u.*, s.created_at AS session_created FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token = ? OR s.token = ?",
        (digest, token),  # raw-token fallback invalidates sessions created by older builds
    ).fetchone()
    if not row:
        raise HTTPException(401, "Invalid session. Please log in again.")
    created = datetime.fromisoformat(row["session_created"])
    if datetime.now(timezone.utc) - created > timedelta(hours=SESSION_HOURS):
        db.execute("DELETE FROM sessions WHERE token IN (?,?)", (digest, token))
        db.commit()
        raise HTTPException(401, "Session expired. Please log in again.")
    user = _public_user(row)
    user["token"] = token
    return user


def require_roles(*roles: str):
    def dep(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(403, "Your role is not allowed to do this.")
        return user

    return dep


MANAGERS = ("project_manager", "admin")

# ----------------------------------------------------------------------------
# FR8: Authentication endpoints
# ----------------------------------------------------------------------------
@app.post("/api/auth/register", status_code=201)
def register(body: RegisterIn, db=Depends(get_db)):
    duplicate = db.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE OR email = ? COLLATE NOCASE LIMIT 1",
        (body.username, body.email),
    ).fetchone()
    if duplicate:
        raise HTTPException(409, "That username or email is already registered.")
    try:
        cur = db.execute(
            "INSERT INTO users (username, email, password_hash, full_name, role, expertise, avatar_initials, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                body.username,
                body.email,
                hash_password(body.password),
                body.full_name or body.username,
                body.role,
                body.expertise,
                body.username[:2].upper(),
                now_iso(),
            ),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That username or email is already registered.")
    if body.role in ("developer", "qa_tester"):
        save_profile(db, cur.lastrowid, body.full_name or body.username, skills=parse_skill_list(body.expertise))
    return {"id": cur.lastrowid, "username": body.username, "role": body.role}


@app.post("/api/auth/login")
def login(body: LoginIn, db=Depends(get_db)):
    key = body.username.lower()
    row = db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE OR email = ? COLLATE NOCASE LIMIT 1", (key, key)
    ).fetchone()
    lockout_key = f"user:{row['id']}" if row else f"unknown:{key}"
    _check_lockout(lockout_key)
    ok = verify_password(body.password, row["password_hash"] if row else DUMMY_HASH)
    if not row or not ok:
        _FAILS.setdefault(lockout_key, []).append(time.time())
        raise HTTPException(401, "Invalid username or password.")
    _FAILS.pop(lockout_key, None)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
    db.execute("DELETE FROM sessions WHERE user_id = ? AND created_at < ?", (row["id"], cutoff))
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?,?,?)", (token_digest(token), row["id"], now_iso()))
    return {"token": token, "user": _public_user(row)}


@app.post("/api/auth/logout")
def logout(user: dict = Depends(current_user), db=Depends(get_db)):
    db.execute("DELETE FROM sessions WHERE token IN (?,?)", (token_digest(user["token"]), user["token"]))
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(current_user)):
    return {k: v for k, v in user.items() if k != "token"}


@app.get("/api/users")
def list_users(user: dict = Depends(require_roles("admin")), db=Depends(get_db)):
    rows = db.execute(
        "SELECT id,username,full_name,email,role,expertise,created_at FROM users ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


@app.patch("/api/users/{user_id}/role")
def update_user_role(user_id: int, body: UserRoleIn, user: dict = Depends(require_roles("admin")), db=Depends(get_db)):
    target = db.execute("SELECT id,role FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        raise HTTPException(404, "User not found.")
    if target["role"] == "admin" and body.role != "admin":
        admins = db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]
        if admins <= 1:
            raise HTTPException(409, "The last administrator cannot be demoted.")
    db.execute("UPDATE users SET role = ? WHERE id = ?", (body.role, user_id))
    return {"id": user_id, "role": body.role}


# ----------------------------------------------------------------------------
# Projects
# ----------------------------------------------------------------------------
@app.post("/api/projects", status_code=201)
def create_project(body: ProjectIn, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    ts = now_iso()
    cur = db.execute(
        "INSERT INTO projects (name, description, owner_id, updated_at) VALUES (?,?,?,?)",
        (body.name, body.description, user["id"], ts),
    )
    db.execute(
        "INSERT OR IGNORE INTO project_members(project_id,user_id,added_by,created_at) VALUES(?,?,?,?)",
        (cur.lastrowid, user["id"], user["id"], ts),
    )
    return {"id": cur.lastrowid, "name": body.name}


@app.get("/api/projects")
def list_projects(user: dict = Depends(current_user), db=Depends(get_db)):
    if user["role"] == "admin":
        rows = db.execute(
            "SELECT p.id, p.name, p.description, p.status, p.updated_at, u.username AS owner "
            "FROM projects p JOIN users u ON u.id = p.owner_id ORDER BY p.id DESC"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT DISTINCT p.id, p.name, p.description, p.status, p.updated_at, u.username AS owner "
            "FROM projects p JOIN users u ON u.id=p.owner_id "
            "JOIN project_members m ON m.project_id=p.id "
            "WHERE m.user_id=? ORDER BY p.id DESC", (user["id"],),
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        pid = item["id"]
        counts = db.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END),0) AS done_cnt "
            "FROM tasks t JOIN sprints s ON s.id=t.sprint_id WHERE s.project_id=?", (pid,)
        ).fetchone()
        sprint = db.execute(
            "SELECT name, end_date, status FROM sprints WHERE project_id=? ORDER BY id DESC LIMIT 1", (pid,)
        ).fetchone()
        item["task_count"] = counts["total"]
        item["done_count"] = counts["done_cnt"]
        item["member_count"] = db.execute("SELECT COUNT(*) FROM project_members WHERE project_id=?", (pid,)).fetchone()[0]
        item["open_risk_count"] = db.execute(
            "SELECT COUNT(*) FROM risk_alerts WHERE project_id=? AND status='open'", (pid,)
        ).fetchone()[0]
        item["sprint_name"] = sprint["name"] if sprint else None
        item["sprint_end_date"] = sprint["end_date"] if sprint else None
        result.append(item)
    return result


@app.get("/api/projects/{project_id}/members")
def list_project_members(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    rows = db.execute(
        "SELECT u.id,u.username,u.full_name,u.role,m.created_at "
        "FROM project_members m JOIN users u ON u.id=m.user_id "
        "WHERE m.project_id=? ORDER BY u.username COLLATE NOCASE", (project_id,),
    ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/projects/{project_id}/members", status_code=201)
def add_project_member(project_id: int, body: ProjectMemberIn,
                       user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    _project_for_user(db, project_id, user, manager_only=True)
    target = db.execute(
        "SELECT id,role FROM users WHERE username=? COLLATE NOCASE", (body.username,)
    ).fetchone()
    if not target:
        raise HTTPException(404, "Registered user not found.")
    if target["role"] == "admin":
        raise HTTPException(422, "Administrators already have project access.")
    db.execute(
        "INSERT OR IGNORE INTO project_members(project_id,user_id,added_by,created_at) VALUES(?,?,?,?)",
        (project_id, target["id"], user["id"], now_iso()),
    )
    return {"project_id": project_id, "user_id": target["id"], "username": body.username}



def _get_project(db, project_id: int):
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Project not found.")
    return row


def _project_for_user(db, project_id: int, user: dict, manager_only: bool = False):
    project = _get_project(db, project_id)
    member = project["owner_id"] == user["id"] or user["role"] == "admin"
    if not member:
        member = db.execute(
            "SELECT 1 FROM project_members WHERE project_id=? AND user_id=?",
            (project_id, user["id"]),
        ).fetchone() is not None
    if not member:
        raise HTTPException(404, "Project not found.")
    if manager_only and user["role"] not in MANAGERS:
        raise HTTPException(403, "Project manager access is required.")
    return project


# ----------------------------------------------------------------------------
# FR1: text extraction from uploaded DOCX / PDF
# ----------------------------------------------------------------------------
def extract_text(filename: str, data: bytes) -> str:
    ext = os.path.splitext(filename.lower())[1]
    if ext not in (".doc", ".docx", ".pdf"):
        raise HTTPException(400, "Only DOC, DOCX and PDF files are accepted.")
    if not data:
        raise HTTPException(400, "The uploaded file is empty.")

    if ext == ".pdf":
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "This file is not a valid PDF.")
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise HTTPException(503, "PDF reading is unavailable. Install project dependencies (pypdf) and restart the server.") from exc
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception:
            raise HTTPException(400, "The PDF could not be read. It may be damaged or encrypted.")
    elif ext == ".docx":
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise HTTPException(400, "This file is not a valid DOCX document.")
        try:
            from docx import Document
        except ImportError as exc:
            raise HTTPException(503, "DOCX reading is unavailable. Install project dependencies (python-docx) and restart the server.") from exc
        try:
            document = Document(io.BytesIO(data))
            parts = [p.text for p in document.paragraphs]
            for table in document.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text.strip() for c in row.cells))
            text = "\n".join(parts)
        except Exception:
            raise HTTPException(400, "The DOCX file could not be read.")
    else:
        converter = shutil.which("antiword") or shutil.which("soffice") or shutil.which("libreoffice")
        if not converter:
            raise HTTPException(400, "Legacy DOC parsing is unavailable on this server. Install antiword or LibreOffice, or save the document as DOCX.")
        with tempfile.TemporaryDirectory(prefix="sprintops-doc-") as workdir:
            source = Path(workdir) / "upload.doc"
            source.write_bytes(data)
            try:
                if Path(converter).name.lower().startswith("antiword"):
                    result = subprocess.run([converter, str(source)], capture_output=True, timeout=20, check=True)
                    text = result.stdout.decode("utf-8", errors="replace")
                else:
                    subprocess.run([converter, "--headless", "--convert-to", "txt:Text", "--outdir", workdir, str(source)],
                                   capture_output=True, timeout=20, check=True)
                    converted = Path(workdir) / "upload.txt"
                    text = converted.read_text("utf-8", errors="replace") if converted.exists() else ""
            except (subprocess.SubprocessError, OSError):
                raise HTTPException(400, "The DOC document could not be converted to readable text.")

    text = text.strip()
    if not text:
        raise HTTPException(
            422,
            "No readable text was found in this file. If it is a scanned PDF, please upload a text-based file instead.",
        )
    return text


# ----------------------------------------------------------------------------
# FR10: deterministic fallback engine (rule-based, always works offline)
# ----------------------------------------------------------------------------
BASE_DDL = (
    "CREATE TABLE users (\n"
    "    id INTEGER PRIMARY KEY,\n"
    "    name TEXT NOT NULL,\n"
    "    email TEXT NOT NULL UNIQUE,\n"
    "    created_at TEXT NOT NULL\n"
    ");"
)

CATALOG = [
    {
        "key": "auth", "name": "User Authentication", "complexity": 5,
        "words": ["login", "signup", "sign up", "register", "password", "auth", "account"],
        "ddl": "CREATE TABLE user_sessions (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER NOT NULL REFERENCES users(id),\n    token_hash TEXT NOT NULL UNIQUE,\n    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP\n);",
        "endpoints": [("POST", "/auth/register", "Create an account"), ("POST", "/auth/login", "Log in and get a token")],
    },
    {
        "key": "payment", "name": "Payment Processing", "complexity": 8,
        "words": ["payment", "checkout", "stripe", "billing", "invoice", "paypal", "card"],
        "ddl": "CREATE TABLE payments (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER NOT NULL REFERENCES users(id),\n    order_id INTEGER REFERENCES orders(id),\n    amount_minor INTEGER NOT NULL CHECK (amount_minor >= 0),\n    currency TEXT NOT NULL CHECK (length(currency) = 3),\n    status TEXT NOT NULL CHECK (status IN ('pending','authorized','captured','failed','refunded')),\n    provider_ref TEXT UNIQUE,\n    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP\n);",
        "endpoints": [("POST", "/payments", "Create a payment"), ("GET", "/payments/{id}", "Get payment status")],
    },
    {
        "key": "catalog", "name": "Product Catalog", "complexity": 5,
        "words": ["product", "catalog", "inventory", "item", "shop", "store"],
        "ddl": "CREATE TABLE products (\n    id INTEGER PRIMARY KEY,\n    name TEXT NOT NULL CHECK (length(trim(name)) > 0),\n    description TEXT,\n    price_minor INTEGER NOT NULL CHECK (price_minor >= 0),\n    stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),\n    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),\n    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP\n);",
        "endpoints": [("GET", "/products", "List products"), ("POST", "/products", "Add a product")],
    },
    {
        "key": "orders", "name": "Order Management", "complexity": 5,
        "words": ["order", "cart", "purchase", "shipping", "delivery"],
        "ddl": "CREATE TABLE orders (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER NOT NULL REFERENCES users(id),\n    status TEXT NOT NULL CHECK (status IN ('draft','pending_payment','paid','preparing','shipped','delivered','cancelled')),\n    total_minor INTEGER NOT NULL CHECK (total_minor >= 0),\n    currency TEXT NOT NULL CHECK (length(currency) = 3),\n    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP\n);\nCREATE TABLE order_items (\n    id INTEGER PRIMARY KEY,\n    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,\n    product_id INTEGER NOT NULL REFERENCES products(id),\n    quantity INTEGER NOT NULL CHECK (quantity > 0),\n    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor >= 0),\n    UNIQUE(order_id, product_id)\n);",
        "endpoints": [("POST", "/orders", "Place an order"), ("GET", "/orders/{id}", "Get order details")],
    },
    {
        "key": "delivery", "name": "Delivery Tracking", "complexity": 5,
        "words": ["delivery", "shipment", "tracking", "courier"],
        "ddl": "CREATE TABLE deliveries (\n    id INTEGER PRIMARY KEY,\n    order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),\n    status TEXT NOT NULL CHECK (status IN ('queued','preparing','out_for_delivery','delivered','failed')),\n    tracking_code TEXT UNIQUE,\n    estimated_at TEXT,\n    delivered_at TEXT\n);",
        "endpoints": [("GET", "/orders/{id}/delivery", "Get delivery status"), ("PATCH", "/deliveries/{id}/status", "Update delivery status")],
    },
    {
        "key": "notify", "name": "Notifications", "complexity": 3,
        "words": ["notification", "email", "sms", "alert", "reminder"],
        "ddl": "CREATE TABLE notifications (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER NOT NULL REFERENCES users(id),\n    message TEXT NOT NULL,\n    channel TEXT NOT NULL,\n    is_read INTEGER NOT NULL DEFAULT 0,\n    created_at TEXT NOT NULL\n);",
        "endpoints": [("GET", "/notifications", "List my notifications"), ("POST", "/notifications/{id}/read", "Mark as read")],
    },
    {
        "key": "search", "name": "Search and Filtering", "complexity": 3,
        "words": ["search", "filter", "sort"],
        "ddl": "CREATE TABLE search_logs (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER REFERENCES users(id),\n    query TEXT NOT NULL,\n    created_at TEXT NOT NULL\n);",
        "endpoints": [("GET", "/search", "Search with filters")],
    },
    {
        "key": "reports", "name": "Reporting Dashboard", "complexity": 5,
        "words": ["report", "dashboard", "analytics", "chart", "export"],
        "ddl": "CREATE TABLE report_snapshots (\n    id INTEGER PRIMARY KEY,\n    name TEXT NOT NULL,\n    payload TEXT NOT NULL,\n    created_at TEXT NOT NULL\n);",
        "endpoints": [("GET", "/reports", "List reports"), ("GET", "/reports/{id}/export", "Export a report")],
    },
    {
        "key": "chat", "name": "Messaging", "complexity": 5,
        "words": ["chat", "message", "comment", "inbox"],
        "ddl": "CREATE TABLE conversations (\n    id INTEGER PRIMARY KEY,\n    title TEXT,\n    created_at TEXT NOT NULL\n);\nCREATE TABLE messages (\n    id INTEGER PRIMARY KEY,\n    conversation_id INTEGER NOT NULL REFERENCES conversations(id),\n    sender_id INTEGER NOT NULL REFERENCES users(id),\n    body TEXT NOT NULL,\n    sent_at TEXT NOT NULL\n);",
        "endpoints": [("GET", "/conversations", "List conversations"), ("POST", "/conversations/{id}/messages", "Send a message")],
    },
    {
        "key": "booking", "name": "Booking and Scheduling", "complexity": 5,
        "words": ["booking", "appointment", "reservation", "schedule", "calendar"],
        "ddl": "CREATE TABLE bookings (\n    id INTEGER PRIMARY KEY,\n    user_id INTEGER NOT NULL REFERENCES users(id),\n    starts_at TEXT NOT NULL,\n    ends_at TEXT NOT NULL,\n    status TEXT NOT NULL\n);",
        "endpoints": [("POST", "/bookings", "Create a booking"), ("GET", "/bookings", "List bookings")],
    },
    {
        "key": "files", "name": "File Management", "complexity": 3,
        "words": ["upload", "file", "document", "attachment", "image"],
        "ddl": "CREATE TABLE files (\n    id INTEGER PRIMARY KEY,\n    owner_id INTEGER NOT NULL REFERENCES users(id),\n    filename TEXT NOT NULL,\n    mime_type TEXT,\n    size_bytes INTEGER NOT NULL,\n    uploaded_at TEXT NOT NULL\n);",
        "endpoints": [("POST", "/files", "Upload a file"), ("GET", "/files/{id}", "Download a file")],
    },
]

GENERIC_FEATURE = {
    "key": "core", "name": "Core Feature", "complexity": 5, "words": [],
    "ddl": "CREATE TABLE items (\n    id INTEGER PRIMARY KEY,\n    owner_id INTEGER NOT NULL REFERENCES users(id),\n    title TEXT NOT NULL,\n    details TEXT,\n    created_at TEXT NOT NULL\n);",
    "endpoints": [("GET", "/items", "List items"), ("POST", "/items", "Create an item")],
}


def snap_fib(n) -> int:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return 3
    return min(FIB, key=lambda f: abs(f - n))


def detect_features(text: str) -> list:
    low = (text or "").casefold()
    found = []
    for feature in CATALOG:
        for word in feature["words"]:
            pattern = r"(?<![a-z0-9])" + re.escape(word.casefold()) + r"(?:s|es)?(?![a-z0-9])"
            if re.search(pattern, low):
                found.append(feature)
                break
    by_key = {feature["key"]: feature for feature in CATALOG}
    keys = {feature["key"] for feature in found}
    if "payment" in keys or "delivery" in keys:
        keys.update(("orders", "catalog"))
    if "orders" in keys:
        keys.add("catalog")
    found = [by_key[key] for key in keys if key in by_key]
    order = {"auth": 0, "catalog": 1, "orders": 2, "payment": 3, "booking": 4,
             "delivery": 5, "notify": 6, "search": 7, "files": 8, "reports": 9, "chat": 10}
    found.sort(key=lambda item: order.get(item["key"], 99))
    return found or [GENERIC_FEATURE]


def _architecture_summary(features: list[dict]) -> tuple[str, list[dict], list[str], list[str]]:
    names = [feature["name"] for feature in features]
    readable = ", ".join(names[:-1]) + (" and " if len(names) > 1 else "") + (names[-1] if names else "the requested feature")
    overview = (
        f"A role-aware client sends validated requests to a REST API. Application services handle {readable}, "
        "enforce access rules, and persist business records in a relational database. "
        "External providers are called only where the approved requirement needs them."
    )
    components = [
        {"name": "Web or mobile client", "responsibility": "Collect user input and show loading, empty, success, and error states."},
        {"name": "REST API and access control", "responsibility": "Validate requests, authenticate users, enforce permissions, and return consistent responses."},
    ]
    components.extend({"name": feature["name"], "responsibility": f"Implement the user and data workflow for {feature['name'].lower()}."} for feature in features)
    components.append({"name": "Relational database", "responsibility": "Persist normalized records with keys, constraints, and relationships."})
    assumptions = [
        "Product rules, expected traffic, retention periods, and service-level targets need owner confirmation before release.",
        "Every write operation validates input and checks the signed-in user's role and access to the record.",
    ]
    security = [
        "Do not store credentials, session secrets, or card numbers as plain text.",
        "Return only records a user may access; log actionable errors without exposing secrets.",
    ]
    keys = {feature["key"] for feature in features}
    if "payment" in keys:
        assumptions.append("A payment provider processes card data; the application stores only a provider reference and payment status.")
        security.append("Verify payment-provider callbacks and make order and payment updates idempotent.")
    if "files" in keys:
        assumptions.append("Allowed file types, maximum upload size, retention, and private-access rules need confirmation.")
    if "booking" in keys:
        assumptions.append("The product owner must confirm time-zone, cancellation, and double-booking rules.")
    return overview, components[:14], assumptions[:6], security[:6]


def _extract_domain_modules(text: str, features: list[dict]) -> list[str]:
    """Extract domain-specific module names from the requirement text so fallback architectures reflect the actual prompt."""
    modules: list[str] = []
    seen: set[str] = set()
    stop = {
        "system", "platform", "application", "app", "website", "web", "mobile", "portal",
        "software", "project", "feature", "features", "user", "users", "admin", "manager",
        "data", "database", "api", "service", "services", "module", "modules", "support",
        "should", "must", "need", "needs", "with", "that", "this", "from", "into", "have",
        "allow", "allows", "enable", "enables", "create", "manage", "management", "build",
    }
    # 1. Extract comma/and/bullet-separated phrases or capitalized domain terms
    for raw in re.split(r"[,;\n•\-]+|\band\b|\bwith\b", text):
        cleaned = re.sub(r"[^A-Za-z0-9\s]", " ", raw).strip()
        words = [w for w in cleaned.split() if len(w) > 2 and w.casefold() not in stop]
        if 1 <= len(words) <= 3:
            label = " ".join(w.capitalize() for w in words)
            key = label.casefold()
            if key not in seen:
                seen.add(key)
                modules.append(label)
        if len(modules) >= 5:
            break
    # 2. Supplement with detected feature names if we have fewer than 3 modules
    for feat in features:
        name = feat["name"]
        if name.casefold() not in seen:
            seen.add(name.casefold())
            modules.append(name)
        if len(modules) >= 6:
            break
    return modules[:6] or ["Core Domain Service"]


def fallback_architecture(text: str) -> dict:
    features = detect_features(text)
    domain_modules = _extract_domain_modules(text, features)
    overview, components, assumptions, security = _architecture_summary(features)
    # Tailor overview and components to the specific requirement text
    first_sentence = re.split(r"[.\n!?]+", text.strip())[0].strip()[:180]
    if first_sentence:
        overview = (
            f"Architecture tailored for: \"{first_sentence}\". "
            f"A role-aware client sends validated requests to a REST API gateway. "
            f"Domain services ({', '.join(domain_modules[:4])}) enforce business rules and persist records in a relational database."
        )
    existing_comp_names = {c["name"].casefold() for c in components}
    for mod in domain_modules:
        if mod.casefold() not in existing_comp_names:
            components.insert(-1, {"name": f"{mod} Service", "responsibility": f"Handle {mod.lower()} workflows, validation, and persistence."})
            existing_comp_names.add(mod.casefold())
    components = components[:14]

    ddl = "\n\n".join([BASE_DDL] + [feature["ddl"].strip() for feature in features])
    endpoints = [{"method": method, "path": path, "summary": summary}
                 for feature in features for method, path, summary in feature["endpoints"]][:30]
    lines = [
        "flowchart TD",
        "    ACTOR[End User or Staff] --> CLIENT[Web / Mobile Client]",
        "    CLIENT --> API[REST API Gateway]",
        "    API --> AUTH[Auth & Role Access Control]",
        "    AUTH --> DOMAIN[Core Domain Orchestrator]",
        "    DOMAIN --> DB[(Relational Database)]",
    ]
    for index, mod in enumerate(domain_modules, 1):
        node = f"MOD{index}"
        safe_label = re.sub(r"[\[\]()\"`<>]", "", mod)[:40]
        lines.append(f"    DOMAIN --> {node}[{safe_label}]")
        lines.append(f"    {node} --> DB")
    for feature in features:
        if feature["key"] == "payment":
            lines.append("    MOD1 --> GATEWAY[Payment Provider]")
        if feature["key"] == "notify":
            lines.append("    DOMAIN --> MESSAGING[Email / SMS Provider]")
    return {"overview": overview, "components": components, "assumptions": assumptions,
            "security_considerations": security, "ddl": ddl, "endpoints": endpoints,
            "mermaid": "\n".join(lines)}


def fallback_tasks(text: str, architecture: Optional[dict] = None) -> list:
    architecture = architecture or fallback_architecture(text)
    tasks = []
    for feature in detect_features(text)[:8]:
        name, complexity = feature["name"], feature["complexity"]
        words = [word.casefold() for word in feature["words"]]
        feature_endpoints = [item for item in architecture.get("endpoints", [])
                             if any(word in (item.get("summary", "") + " " + item.get("path", "")).casefold()
                                    for word in words)]
        paths = ", ".join(item["method"] + " " + item["path"] for item in feature_endpoints[:4])
        scope = name + (f" ({paths})" if paths else "")
        tasks.extend([
            {"title": f"Build {name} API and data rules",
             "description": f"Implement the {scope} server workflow. Validate inputs, enforce ownership and roles, persist multi-step changes safely, and return documented errors.",
             "role": "Backend", "story_points": snap_fib(complexity),
             "acceptance_criteria": f"Valid authorized requests persist the expected {name.lower()} records. Invalid, duplicate, and unauthorized requests make no partial changes and return controlled errors."},
            {"title": f"Deliver {name} screens and states",
             "description": f"Build responsive {name.lower()} screens with accessible controls, input validation, loading, empty, success, and recoverable error states.",
             "role": "Frontend", "story_points": snap_fib(complexity * 0.6),
             "acceptance_criteria": f"A user completes the {name.lower()} flow on desktop and mobile; success is clear and validation errors can be corrected without losing safe input."},
            {"title": f"Verify {name} acceptance and failure paths",
             "description": f"Cover the {name.lower()} happy path, invalid values, permissions, repeat submissions, persistence, and recovery from service errors.",
             "role": "QA", "story_points": snap_fib(complexity * 0.4),
             "acceptance_criteria": f"Automated positive and negative checks pass for {name.lower()}; stored results are correct, unauthorized or duplicate actions are controlled, and defects are recorded."},
        ])
    return tasks[:24]


# ----------------------------------------------------------------------------
# AI agents (local models). Any failure returns None -> fallback engine is used.
# ----------------------------------------------------------------------------
ROLE_MAP = {"frontend": "Frontend", "fe": "Frontend", "backend": "Backend", "be": "Backend",
            "qa": "QA", "testing": "QA", "test": "QA"}


def ddl_is_valid(ddl: str) -> bool:
    """Only plain CREATE TABLE/INDEX statements are allowed, and they must run in SQLite."""
    statements = [s.strip() for s in ddl.split(";") if s.strip()]
    if not statements:
        return False
    for s in statements:
        if not re.match(r"(?is)^create\s+(unique\s+)?(table|index)\b", s):
            return False
    if not any(re.match(r"(?is)^create\s+table\b", s) for s in statements):
        return False
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(ddl)
        return True
    except sqlite3.Error:
        return False
    finally:
        mem.close()


async def _call_model(port: int, model: str, prompt: str):
    async with httpx.AsyncClient(timeout=MODEL_TIMEOUT, trust_env=False) as client:
        r = await client.post(
            f"http://127.0.0.1:{port}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
        )
        r.raise_for_status()
        return json.loads(r.json()["response"])


async def agent_architecture(text: str):
    prompt = (
        "Act as a principal software architect preparing a reviewable production design. "
        "Return one valid JSON object only with keys overview (one concise paragraph), "
        "components ([{name,responsibility}]), assumptions ([short, explicit items]), "
        "security_considerations ([specific controls]), ddl (one SQL string), "
        "endpoints ([{method,path,summary}]), and mermaid (a flowchart TD string).\n"
        "Design rules: stay inside the supplied requirement; mark unknown business rules as assumptions; "
        "use normalized tables with primary keys, foreign keys, uniqueness and sensible CHECK constraints; "
        "never store passwords, tokens, or card numbers in plain text; use integer minor currency units; "
        "use resource-oriented endpoints with useful summaries; show actor, client, API/auth, business services, "
        "data store, and only external providers the feature actually needs in the flowchart. Use simple node IDs "
        "and square-bracket labels with explicit arrow lines. Avoid generic placeholders when the requirement "
        "provides domain terms. Do not claim an integration is configured when it is only proposed.\n"
        "Feature requirement:\n" + text
    )
    try:
        data = await _call_model(ARCH_MODEL[1], ARCH_MODEL[0], prompt)
        if not isinstance(data, dict):
            return None
        eps = []
        for endpoint in data.get("endpoints", []) if isinstance(data.get("endpoints"), list) else []:
            if not isinstance(endpoint, dict):
                continue
            method = str(endpoint.get("method", "")).strip().upper()
            path = str(endpoint.get("path", "")).strip()
            summary = str(endpoint.get("summary", "")).strip()
            if method in ("GET", "POST", "PUT", "PATCH", "DELETE") and path.startswith("/") and summary:
                eps.append({"method": method, "path": path[:250], "summary": summary[:300]})
        mermaid = str(data.get("mermaid", "")).strip()
        if (not isinstance(data.get("ddl"), str) or not ddl_is_valid(data["ddl"])
                or len(eps) < 2 or len(mermaid) > 20000
                or not mermaid.startswith(("flowchart", "graph")) or "-->" not in mermaid):
            return None
        defaults = fallback_architecture(text)
        raw_components = data.get("components") if isinstance(data.get("components"), list) else []
        components = [{"name": str(item["name"]).strip()[:100],
                       "responsibility": str(item["responsibility"]).strip()[:400]}
                      for item in raw_components[:14] if isinstance(item, dict)
                      and str(item.get("name", "")).strip() and str(item.get("responsibility", "")).strip()]
        raw_assumptions = data.get("assumptions") if isinstance(data.get("assumptions"), list) else []
        raw_security = data.get("security_considerations") if isinstance(data.get("security_considerations"), list) else []
        assumptions = [str(item).strip()[:400] for item in raw_assumptions if str(item).strip()][:8]
        security = [str(item).strip()[:400] for item in raw_security if str(item).strip()][:8]
        return {
            "overview": str(data.get("overview") or defaults["overview"]).strip()[:1600],
            "components": components or defaults["components"],
            "assumptions": assumptions or defaults["assumptions"],
            "security_considerations": security or defaults["security_considerations"],
            "ddl": data["ddl"].strip(), "endpoints": eps[:30], "mermaid": mermaid,
        }
    except Exception:
        return None


async def agent_tasks(text: str, architecture: Optional[dict] = None):
    architecture_context = json.dumps(architecture or {}, ensure_ascii=False)[:12000]
    prompt = (
        "Act as an experienced delivery lead. Return ONLY valid JSON: "
        '{"tasks":[{"title":"...","description":"...","role":"Frontend|Backend|QA",'
        '"story_points":1,"acceptance_criteria":"..."}]}. '
        "Create a small, complete, architecture-traceable sprint backlog of 3-24 distinct tasks. "
        "Include at least one Frontend, Backend, and QA task. Use only Fibonacci points 1,2,3,5,8,13. Prefer smaller tasks; use 13 only when the outcome cannot be split further, and explain why in its description. "
        "Each task must be independently actionable, name its user-visible or API/data outcome, and include "
        "a concrete Given/When/Then or observable acceptance check. Include validation, permissions, failure "
        "states, and tests where relevant. Do not duplicate work, invent endpoints/tables, or write vague tasks "
        "such as 'do the backend'. Keep scope inside one two-week sprint and do not assign people.\n"
        "Feature requirement:\n" + text + "\nApproved architecture JSON:\n" + architecture_context
    )
    try:
        data = await _call_model(TASK_MODEL[1], TASK_MODEL[0], prompt)
        raw_tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(raw_tasks, list):
            return None
        out, seen = [], set()
        for task in raw_tasks[:30]:
            if not isinstance(task, dict):
                continue
            role = ROLE_MAP.get(str(task.get("role", "")).strip().lower())
            title = str(task.get("title", "")).strip()
            description = str(task.get("description", "")).strip()
            criteria = str(task.get("acceptance_criteria", "")).strip()
            try:
                points = int(task.get("story_points"))
            except (TypeError, ValueError):
                continue
            key = re.sub(r"\W+", " ", title.casefold()).strip()
            if (not role or not 5 <= len(title) <= 180 or len(description) < 25
                    or len(criteria) < 20 or points not in FIB or key in seen):
                continue
            seen.add(key)
            out.append({"title": title[:200], "description": description[:1000], "role": role,
                        "story_points": points, "acceptance_criteria": criteria[:1000]})
        if len(out) < 3 or {item["role"] for item in out} != {"Frontend", "Backend", "QA"}:
            return None
        return out
    except Exception:
        return None


def _md_cell(value) -> str:
    return str(value or "").replace("|", chr(92) + "|").replace("\r", " ").replace("\n", " ").strip()


def build_srs_markdown(project_name: str, requirement: str, arch: dict, tasks: list,
                       used_fallback: bool, status: str = "Draft", created_at: Optional[str] = None) -> str:
    source = "Verified deterministic fallback" if used_fallback else "Local AI-assisted draft; human review required"
    lines = [
        f"# Software Requirements Specification: {project_name}", "",
        f"**Document status:** {status}  ", f"**Generated:** {created_at or now_iso()}  ", f"**Generation path:** {source}", "",
        "## 1. Purpose and scope", "",
        "This document translates the submitted feature request into a reviewable solution and delivery plan. "
        "Only the source requirement is treated as confirmed scope. Proposed controls and assumptions are called out for owner review.", "",
        "## 2. Source requirement", "", requirement.strip(), "",
        "## 3. Functional requirements", "",
    ]
    endpoints = arch.get("endpoints", [])
    if endpoints:
        for index, item in enumerate(endpoints, 1):
            lines.append(f"- **FR-{index:02d}:** {_md_cell(item.get('method'))} {_md_cell(item.get('path'))} - {_md_cell(item.get('summary'))}")
    elif tasks:
        for index, task in enumerate(tasks, 1):
            lines.append(f"- **FR-{index:02d}:** {_md_cell(task.get('title'))} - {_md_cell(task.get('acceptance_criteria'))}")
    else:
        lines.append("- Confirm the user-visible behaviors, roles, and failure outcomes with the product owner before architecture approval.")
    lines += ["", "## 4. Proposed solution", "", arch.get("overview", "Architecture summary requires review."), "",
              "## 5. Architecture components", "", "| Component | Responsibility |", "|---|---|"]
    lines.extend(f"| {_md_cell(item.get('name'))} | {_md_cell(item.get('responsibility'))} |" for item in arch.get("components", []))
    lines += ["", "## 6. Data model and API contract", "", "### Relational schema", "", "```sql",
              arch.get("ddl", "-- Review the generated schema."), "```", "", "### API endpoints", "",
              "| Method | Path | Purpose |", "|---|---|---|"]
    if endpoints:
        lines.extend(f"| {_md_cell(item.get('method'))} | {_md_cell(item.get('path'))} | {_md_cell(item.get('summary'))} |" for item in endpoints)
    else:
        lines.append("| - | - | No API endpoints supplied; confirm during review. |")
    lines += ["", "## 7. End-to-end solution flow", "", "```mermaid",
              arch.get("mermaid", "flowchart TD\nA[User] --> B[Application]"), "```", "",
              "## 8. Assumptions and decisions to confirm", ""]
    lines.extend(f"- {item}" for item in arch.get("assumptions", []))
    if not arch.get("assumptions"):
        lines.append("- Confirm unresolved product rules, roles, data retention, and operational targets during review.")
    lines += ["", "## 9. Security and quality considerations", "", "### Security controls", ""]
    lines.extend(f"- {item}" for item in arch.get("security_considerations", []))
    if not arch.get("security_considerations"):
        lines.append("- Apply least privilege, validate every write, and avoid logging secrets or sensitive values.")
    lines += ["", "### Quality targets to confirm", "",
              "These are review prompts, not measured or approved service-level commitments.",
              "- Availability and recovery objectives should be agreed with the service owner.",
              "- Define expected load and response-time targets, then benchmark the deployed system.",
              "- Record actionable errors and operational events without exposing credentials or personal data.",
              "- Verify accessibility, supported browsers/devices, backup retention, and recovery procedures.", "",
              "## 10. Sprint backlog", ""]
    if tasks:
        lines += ["| Role | Task | Points | Description | Acceptance check |", "|---|---|---:|---|---|"]
        for task in tasks:
            lines.append("| " + " | ".join(_md_cell(task.get(key)) for key in
                         ("role", "title", "story_points", "description", "acceptance_criteria")) + " |")
    else:
        lines.append("Sprint tasks are created only after a manager approves the architecture draft.")
    lines += ["", "## 11. Review and release gates", "",
              "1. Confirm assumptions, roles, data retention, accessibility, and external-provider responsibilities.",
              "2. Review schema, endpoint permissions, input validation, and failure behavior.",
              "3. Approve the architecture before generating or assigning sprint work.",
              "4. Verify each acceptance check, recovery path, and security control before release.", "",
              "## 12. Generation note", "",
              "AI-generated content can omit domain-specific rules. Review this document with the product owner, "
              "engineering lead, and QA lead before implementation or external distribution.", ""]
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# FR1 + FR10: generate architecture and sprint plan
# ----------------------------------------------------------------------------
AGENTS = (
    ("Architecture Agent", "Spec-to-architecture"),
    ("Task Sizing Agent", "Task breakdown and Fibonacci sizing"),
    ("Skill Matching Agent", "Cosine similarity over developer skill profiles"),
    ("Risk Radar Agent", "Explainable sprint and pull-request risk assessment"),
)


def _begin_agent_run(db, project_id: int, specification_id: int) -> dict[str, int]:
    ts = now_iso()
    ids = {}
    for index, (name, message) in enumerate(AGENTS):
        status = "running" if index == 0 else "queued"
        progress = 5 if index == 0 else 0
        cur = db.execute(
            "INSERT INTO agent_execution_logs(project_id,specification_id,agent_name,status,progress,message,started_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (project_id, specification_id, name, status, progress,
             "Generating architecture" if index == 0 else "Waiting for the approved architecture", ts, ts),
        )
        ids[name] = cur.lastrowid
    db.commit()  # polling clients can observe active work while generation is in flight
    return ids


def _update_agent_run(db, run_id: int, status: str, progress: int, message: str,
                      fallback: bool = False, error: Optional[str] = None) -> None:
    db.execute(
        "UPDATE agent_execution_logs SET status=?,progress=?,message=?,used_fallback=?,error=?,updated_at=? WHERE id=?",
        (status, max(0, min(100, progress)), message[:500], int(fallback), error[:500] if error else None,
         now_iso(), run_id),
    )
    db.commit()


def _save_task_requirements(db, task_id: int, task: dict, feature_text: str) -> list[str]:
    skills = task.get("required_skills") or infer_task_skills(task, feature_text)
    skills = list(dict.fromkeys(_canonical_skill(s) for s in skills if isinstance(s, str) and s.strip()))[:20]
    db.execute("UPDATE tasks SET required_skills=? WHERE id=?", (json.dumps(skills), task_id))
    for skill in skills:
        db.execute("INSERT OR IGNORE INTO task_requirements(task_id,skill,weight) VALUES(?,?,1)", (task_id, skill))
    return skills


@app.post("/api/projects/{project_id}/generate")
async def generate(
    project_id: int,
    text: str = Form(""),
    file: Optional[UploadFile] = File(None),
    user: dict = Depends(require_roles(*MANAGERS)),
    db=Depends(get_db),
):
    project = _project_for_user(db, project_id, user, manager_only=True)
    file_text = ""
    source_filename = None
    if file is not None and file.filename:
        source_filename = Path(file.filename).name[:255]
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "File is too large. The maximum size is 10 MB.")
        file_text = extract_text(file.filename, data)

    combined = "\n\n".join(p for p in (text.strip(), file_text) if p)
    if len(combined) < MIN_PROMPT_CHARS:
        raise HTTPException(400, f"Please provide at least {MIN_PROMPT_CHARS} characters of feature description (typed or from a file).")
    combined = combined[:MAX_PROMPT_CHARS]
    ts = now_iso()
    specification_id = db.execute(
        "INSERT INTO feature_specifications(project_id,submitted_by,content,source_filename,created_at) VALUES(?,?,?,?,?)",
        (project_id, user["id"], combined, source_filename, ts),
    ).lastrowid
    agent_runs = _begin_agent_run(db, project_id, specification_id)
    try:
        arch = await agent_architecture(combined)
        architecture_fallback = arch is None
        if architecture_fallback:
            arch = fallback_architecture(combined)
        architecture_id = db.execute(
            "INSERT INTO generated_architectures(specification_id,architecture_json,used_fallback,status,created_at) "
            "VALUES(?,?,?,'pending_review',?)",
            (specification_id, json.dumps(arch), int(architecture_fallback), ts),
        ).lastrowid
        srs_id = db.execute(
            "INSERT INTO srs_documents(project_id,specification_id,content,status,sprint_count,sprint_duration_days,created_at) "
            "VALUES(?,?,?,'draft',1,14,?)",
            (project_id, specification_id,
             build_srs_markdown(project["name"], combined, arch, [], architecture_fallback), ts),
        ).lastrowid
        _update_agent_run(
            db, agent_runs["Architecture Agent"], "completed", 100,
            "Deterministic architecture fallback generated; review before approval." if architecture_fallback
            else "Architecture generated and validated; waiting for manager review.",
            architecture_fallback,
        )
        db.execute("UPDATE projects SET updated_at=? WHERE id=?", (ts, project_id))
        return {
            "architecture_id": architecture_id,
            "srs_id": srs_id,
            "specification_id": specification_id,
            "specification_text": combined,
            "status": "pending_review",
            "awaiting_approval": True,
            "used_fallback": architecture_fallback,
            "notice": "Architecture fallback used; review the result before approval." if architecture_fallback else None,
            "architecture": arch,
        }
    except Exception as exc:
        for run_id in agent_runs.values():
            _update_agent_run(db, run_id, "failed", 0, "Architecture stage failed.", error=str(exc))
        raise


@app.get("/api/projects/{project_id}/architectures/latest")
def latest_architecture(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    row = db.execute(
        "SELECT a.*,f.content AS specification_text,f.id AS specification_id "
        "FROM generated_architectures a JOIN feature_specifications f ON f.id=a.specification_id "
        "WHERE f.project_id=? ORDER BY a.id DESC LIMIT 1", (project_id,),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["architecture"] = json.loads(result.pop("architecture_json"))
    return result


@app.put("/api/architectures/{architecture_id}")
def update_architecture(architecture_id: int, body: ArchitectureUpdateIn,
                        user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    row = db.execute(
        "SELECT a.*,f.project_id,f.content FROM generated_architectures a "
        "JOIN feature_specifications f ON f.id=a.specification_id WHERE a.id=?",
        (architecture_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Architecture not found.")
    project = _project_for_user(db, row["project_id"], user, manager_only=True)
    if row["status"] != "pending_review":
        raise HTTPException(409, "Only an architecture awaiting review can be edited.")
    architecture = json.loads(row["architecture_json"])
    architecture.update({"ddl": body.ddl, "endpoints": body.endpoints, "mermaid": body.mermaid})
    db.execute("UPDATE generated_architectures SET architecture_json=? WHERE id=?",
               (json.dumps(architecture), architecture_id))
    srs = build_srs_markdown(project["name"], row["content"], architecture, [], bool(row["used_fallback"]))
    db.execute("UPDATE srs_documents SET content=? WHERE specification_id=?", (srs, row["specification_id"]))
    return {"architecture_id": architecture_id, "status": "pending_review", "architecture": architecture}


@app.post("/api/architectures/{architecture_id}/approve")
async def approve_architecture(architecture_id: int,
                               user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    row = db.execute(
        "SELECT a.*,f.project_id,f.content,p.name AS project_name "
        "FROM generated_architectures a JOIN feature_specifications f ON f.id=a.specification_id "
        "JOIN projects p ON p.id=f.project_id WHERE a.id=?",
        (architecture_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Architecture not found.")
    _project_for_user(db, row["project_id"], user, manager_only=True)
    existing = db.execute("SELECT id FROM sprints WHERE specification_id=?", (row["specification_id"],)).fetchone()
    if existing:
        raise HTTPException(409, "A sprint plan has already been generated for this architecture.")
    if row["status"] not in ("pending_review", "approved"):
        raise HTTPException(409, "Architecture cannot be approved in its current state.")
    arch = json.loads(row["architecture_json"])
    db.execute(
        "UPDATE generated_architectures SET status='approved',approved_by=?,approved_at=COALESCE(approved_at,?) WHERE id=?",
        (user["id"], now_iso(), architecture_id),
    )
    db.execute("UPDATE srs_documents SET status='approved' WHERE specification_id=?", (row["specification_id"],))
    run_rows = db.execute(
        "SELECT agent_name,id FROM agent_execution_logs WHERE specification_id=?",
        (row["specification_id"],),
    ).fetchall()
    agent_runs = {item["agent_name"]: item["id"] for item in run_rows}
    try:
        task_run = agent_runs["Task Sizing Agent"]
        _update_agent_run(db, task_run, "running", 10, "Breaking down the approved architecture.")
        tasks = await agent_tasks(row["content"], arch)
        tasks_fallback = tasks is None
        if tasks_fallback:
            tasks = fallback_tasks(row["content"], arch)
        _update_agent_run(
            db, task_run, "completed", 100,
            "Deterministic task templates used." if tasks_fallback else "Architecture-informed tasks and Fibonacci points validated.",
            tasks_fallback,
        )

        count = db.execute("SELECT COUNT(*) FROM sprints WHERE project_id=?", (row["project_id"],)).fetchone()[0]
        start = datetime.now(timezone.utc).date()
        sprint_id = db.execute(
            "INSERT INTO sprints(project_id,specification_id,sprint_number,name,start_date,end_date,duration_days,status) "
            "VALUES(?,?,?,?,?,?,14,'planned')",
            (row["project_id"], row["specification_id"], count + 1, f"Sprint {count + 1}",
             start.isoformat(), (start + timedelta(days=14)).isoformat()),
        ).lastrowid
        saved = []
        for task in tasks:
            required_skills = infer_task_skills(task, row["content"])
            task_id = db.execute(
                "INSERT INTO tasks(sprint_id,title,description,role,status,story_points,acceptance_criteria,required_skills) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (sprint_id, task["title"], task["description"], task["role"], "todo",
                 task["story_points"], task["acceptance_criteria"], json.dumps(required_skills)),
            ).lastrowid
            _save_task_requirements(db, task_id, {**task, "required_skills": required_skills}, row["content"])
            saved.append({**task, "id": task_id, "status": "todo", "required_skills": required_skills})

        skill_run = agent_runs["Skill Matching Agent"]
        _update_agent_run(db, skill_run, "running", 10, "Matching tasks to available developer evidence.")
        bge_used = False
        phi_used = False
        for task in saved:
            task["recommendations"], used_bge, used_phi = await rank_task_matches_with_model(db, task["id"])
            bge_used = bge_used or used_bge
            phi_used = phi_used or used_phi
        allocation_summary = auto_assign_sprint_tasks(db, sprint_id, user["id"])
        refreshed = db.execute(
            "SELECT t.*, u.username AS assignee, u.full_name AS assignee_name, rec.username AS ai_recommended_developer "
            "FROM tasks t LEFT JOIN users u ON u.id=t.assigned_to LEFT JOIN users rec ON rec.id=t.ai_recommended_developer_id "
            "WHERE t.sprint_id=? ORDER BY t.id", (sprint_id,)
        ).fetchall()
        by_id = {r["id"]: dict(r) for r in refreshed}
        for task in saved:
            row_t = by_id.get(task["id"], {})
            task["assigned_to"] = row_t.get("assigned_to")
            task["assignee"] = row_t.get("assignee")
            task["assignee_name"] = row_t.get("assignee_name")
            task["match_score"] = row_t.get("match_score")
            task["assignment_type"] = row_t.get("assignment_type", "unassigned")
            task["manual_override"] = bool(row_t.get("manual_override", 0))
            task["assignment_explanation"] = row_t.get("assignment_explanation")
            task["ai_recommended_developer_id"] = row_t.get("ai_recommended_developer_id")
            task["ai_recommended_developer"] = row_t.get("ai_recommended_developer")
            task["ai_recommended_score"] = row_t.get("ai_recommended_score")

        alloc_note = (
            f"Auto-assigned {allocation_summary['ai_assigned_count']}/{allocation_summary['total_tasks']} tasks"
            + (f" ({allocation_summary['unassigned_count']} unassigned)" if allocation_summary["unassigned_count"] else "")
        )
        _update_agent_run(
            db, skill_run, "completed", 100,
            (f"{EMBED_MODEL[0]} vectors and {MATCH_MODEL[0]} rationale used. " if bge_used and phi_used else
             f"{EMBED_MODEL[0]} vectors used; {MATCH_MODEL[0]} rationale unavailable. " if bge_used else
             "Workload-aware saved-skill profile used; local models unavailable. ") + alloc_note,
            fallback=not (bge_used and phi_used),
        )

        risk_run = agent_runs["Risk Radar Agent"]
        _update_agent_run(db, risk_run, "running", 10, "Assessing workload and available pull-request telemetry.")
        risk_result = await run_risk_agent(db, row["project_id"], sprint_id)
        _update_agent_run(db, risk_run, "completed", 100, risk_result["recommendation"],
                          fallback=not risk_result["model_used"])

        used_fallback = bool(row["used_fallback"]) or tasks_fallback or not (bge_used and phi_used) or not risk_result["model_used"]
        db.execute("UPDATE generated_architectures SET used_fallback=? WHERE id=?",
                   (int(used_fallback), architecture_id))
        db.execute(
            "UPDATE srs_documents SET content=? WHERE specification_id=?",
            (build_srs_markdown(row["project_name"], row["content"], arch, tasks, used_fallback, status="Approved"),
             row["specification_id"]),
        )
        db.execute("UPDATE projects SET updated_at=? WHERE id=?", (now_iso(), row["project_id"]))
        return {
            "architecture_id": architecture_id, "srs_id": db.execute(
                "SELECT id FROM srs_documents WHERE specification_id=?", (row["specification_id"],)
            ).fetchone()["id"],
            "specification_id": row["specification_id"], "sprint_id": sprint_id,
            "status": "approved", "used_fallback": used_fallback,
            "notice": "One or more model stages used deterministic fallback." if used_fallback else None,
            "architecture": arch, "risk": risk_result, "tasks": saved,
            "allocation_summary": allocation_summary,
        }
    except Exception as exc:
        for name, run_id in agent_runs.items():
            latest = db.execute("SELECT status FROM agent_execution_logs WHERE id=?", (run_id,)).fetchone()
            if latest and latest["status"] in ("queued", "running"):
                _update_agent_run(db, run_id, "failed", 0, "Pipeline stage failed.", error=str(exc))
        raise


@app.get("/api/projects/{project_id}/tasks")
def project_tasks(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    query = (
        "SELECT t.id, t.title, t.description, t.role, t.status, t.story_points, t.sprint_id, "
        "t.acceptance_criteria, t.required_skills, t.match_score, t.assigned_to, "
        "t.assignment_type, t.manual_override, t.assignment_explanation, "
        "t.ai_recommended_developer_id, t.ai_recommended_score, "
        "u.id AS assignee_id, u.username AS assignee, u.full_name AS assignee_name, "
        "rec.username AS ai_recommended_developer, rec.full_name AS ai_recommended_name "
        "FROM tasks t JOIN sprints s ON s.id=t.sprint_id "
        "LEFT JOIN users u ON u.id=t.assigned_to "
        "LEFT JOIN users rec ON rec.id=t.ai_recommended_developer_id "
        "WHERE s.project_id=?"
    )
    params = [project_id]
    if user["role"] not in MANAGERS:
        query += " AND t.assigned_to=?"
        params.append(user["id"])
    rows = db.execute(query + " ORDER BY t.id", params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["required_skills"] = json.loads(item["required_skills"] or "[]")
        item["manual_override"] = bool(item["manual_override"])
        item["assignment_type"] = item["assignment_type"] or ("manually_assigned" if item["assigned_to"] else "unassigned")
        result.append(item)
    return result


KANBAN_TRANSITIONS = {
    "todo": {"in_progress"},
    "in_progress": {"todo", "in_review"},
    "in_review": {"in_progress", "done"},
    "done": {"in_review"},
}


def _task_row(db, task_id: int):
    task = db.execute(
        "SELECT t.*, s.project_id FROM tasks t JOIN sprints s ON s.id=t.sprint_id WHERE t.id=?",
        (task_id,),
    ).fetchone()
    if not task:
        raise HTTPException(404, "Task not found.")
    return task


SKILL_ALIASES = {
    "js": "javascript", "ts": "typescript", "py": "python", "qa": "testing",
    "quality assurance": "testing", "rest": "api", "rest api": "api",
    "postgres": "sql", "postgresql": "sql", "sqlite": "sql",
}


def _canonical_skill(value: str) -> str:
    skill = " ".join(value.lower().split())
    return SKILL_ALIASES.get(skill, skill)


GITHUB_TOPIC_SKILLS = {
    "fastapi": "fastapi", "django": "django", "flask": "flask",
    "react": "react", "nextjs": "next.js", "next-js": "next.js",
    "nodejs": "node.js", "node-js": "node.js", "express": "express",
    "vue": "vue", "angular": "angular", "svelte": "svelte",
    "postgresql": "sql", "postgres": "sql", "sqlite": "sql", "mysql": "sql",
    "mongodb": "mongodb", "redis": "redis",
    "docker": "docker", "kubernetes": "kubernetes",
    "aws": "aws", "azure": "azure", "gcp": "gcp",
    "pytest": "pytest", "github-actions": "github actions",
    "spring-boot": "spring boot", "laravel": "laravel",
    "machine-learning": "machine learning", "pytorch": "pytorch",
    "tensorflow": "tensorflow", "flutter": "flutter", "dart": "dart",
    "android": "android", "ios": "ios",
}


def extract_github_skills(repositories: list[dict]) -> dict[str, list[str]]:
    """Extract conservative skill evidence from public repository languages and known topics."""
    evidence: dict[str, list[str]] = {}
    for repo in repositories:
        if not isinstance(repo, dict) or repo.get("fork") or repo.get("archived") or repo.get("private"):
            continue
        repo_name = str(repo.get("full_name") or repo.get("name") or "public repository")[:120]
        language = repo.get("language")
        candidates = []
        if isinstance(language, str) and language.strip():
            candidates.append(_canonical_skill(language))
        topics = repo.get("topics", [])
        if isinstance(topics, list):
            for topic in topics:
                if isinstance(topic, str) and topic.lower() in GITHUB_TOPIC_SKILLS:
                    candidates.append(_canonical_skill(GITHUB_TOPIC_SKILLS[topic.lower()]))
        for skill in set(candidates):
            if skill and len(skill) <= 50:
                evidence.setdefault(skill, [])
                if repo_name not in evidence[skill]:
                    evidence[skill].append(repo_name)
    return {skill: sorted(names) for skill, names in sorted(evidence.items())}


def top_two_developer_matches(matches: list[dict]) -> list[dict]:
    """Return the two highest-ranked candidates; rank_task_matches already sorts by fit/workload."""
    return matches[:2]

def infer_task_skills(task: dict, feature_text: str = "") -> list[str]:
    role = task.get("role", "Backend")
    context = " ".join((task.get("title", ""), task.get("description", ""), feature_text)).lower()
    if role == "Frontend":
        skills = ["html", "css", "javascript"]
        if any(word in context for word in ("payment", "stripe", "checkout")):
            skills.append("stripe.js")
    elif role == "QA":
        skills = ["testing", "api testing", "pytest"]
    else:
        skills = ["python", "fastapi", "sql"]
        if any(word in context for word in ("payment", "stripe", "checkout")):
            skills.extend(("payment integration", "stripe"))
        if any(word in context for word in ("upload", "file", "document")):
            skills.append("file processing")
        if any(word in context for word in ("authentication", "login", "password")):
            skills.append("authentication")
    return list(dict.fromkeys(_canonical_skill(s) for s in skills))


def _cosine_similarity(left: dict[str, float], right: dict[str, float]) -> float:
    dimensions = set(left) | set(right)
    if not dimensions:
        return 0.0
    dot = sum(left.get(k, 0.0) * right.get(k, 0.0) for k in dimensions)
    norm_l = math.sqrt(sum(v * v for v in left.values()))
    norm_r = math.sqrt(sum(v * v for v in right.values()))
    return dot / (norm_l * norm_r) if norm_l and norm_r else 0.0


MAX_DEV_OPEN_TASKS = 6
MAX_DEV_OPEN_POINTS = 24
MIN_AUTO_COMPATIBILITY = 10.0


def _candidate_allocation_score(compatibility: float, open_tasks: int, open_points: int, experience_years: int) -> float:
    workload_penalty = open_tasks * 6.0 + open_points * 1.5
    experience_bonus = min(6.0, max(0, experience_years) * 1.0)
    return round(compatibility - workload_penalty + experience_bonus, 2)


def rank_task_matches(db, task_id: int, project_members_only: bool = False) -> list[dict]:
    task = _task_row(db, task_id)
    req_rows = db.execute("SELECT skill,weight FROM task_requirements WHERE task_id=?", (task_id,)).fetchall()
    requirements = {_canonical_skill(r["skill"]): float(r["weight"]) for r in req_rows}
    db.execute("DELETE FROM task_matches WHERE task_id=?", (task_id,))
    if not requirements:
        return []
    eligible_roles = ("qa_tester", "developer") if task["role"] == "QA" else ("developer",)
    placeholders = ",".join("?" for _ in eligible_roles)
    member_filter = (
        "AND u.id IN (SELECT user_id FROM project_members WHERE project_id=?) "
        if project_members_only else ""
    )
    parameters = (*eligible_roles, task["project_id"]) if project_members_only else eligible_roles
    candidates = db.execute(
        f"SELECT u.id,u.username,u.role,p.full_name,p.experience_years,p.availability, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.assigned_to=u.id AND t.status!='done') AS open_tasks, "
        "(SELECT COALESCE(SUM(t.story_points),0) FROM tasks t WHERE t.assigned_to=u.id AND t.status!='done') AS open_points "
        "FROM users u JOIN developer_profiles p ON p.user_id=u.id "
        f"WHERE u.role IN ({placeholders}) AND p.availability='available' "
        f"{member_filter}ORDER BY u.id",
        parameters,
    ).fetchall()
    ranked = []
    for candidate in candidates:
        skills = db.execute(
            "SELECT skill,proficiency,source,evidence FROM developer_skills WHERE user_id=?", (candidate["id"],)
        ).fetchall()
        profile = {_canonical_skill(row["skill"]): float(row["proficiency"]) / 5.0 for row in skills}
        evidence_sources = sorted({str(row["source"]) for row in skills if row["source"]})
        evidence_details = [str(row["evidence"]) for row in skills if row["evidence"]]
        if not profile:
            continue
        score = round(_cosine_similarity(requirements, profile) * 100, 2)
        matched = sorted(skill for skill in requirements if skill in profile)
        missing = sorted(skill for skill in requirements if skill not in profile)
        open_count = int(candidate["open_tasks"])
        open_points = int(candidate["open_points"] or 0)
        at_capacity = open_count >= MAX_DEV_OPEN_TASKS or (open_points + int(task["story_points"])) > MAX_DEV_OPEN_POINTS
        alloc_score = _candidate_allocation_score(score, open_count, open_points, int(candidate["experience_years"] or 0))
        explanation = f"Matched skills: {', '.join(matched) if matched else 'none'}; matches {len(matched)} of {len(requirements)} required skills"
        explanation += ": " + ", ".join(matched) if matched else "; no direct skill overlap is recorded"
        if missing:
            explanation += "; gaps: " + ", ".join(missing)
        explanation += f". Evidence: saved skill profile; current workload: {open_count} unfinished "
        explanation += "task" if open_count == 1 else "tasks"
        explanation += f" ({open_points} pts)."
        ranked.append({
            "developer_id": candidate["id"], "username": candidate["username"], "user_role": candidate["role"],
            "full_name": candidate["full_name"], "compatibility": score,
            "allocation_score": alloc_score, "at_capacity": at_capacity,
            "matched_skills": matched, "missing_skills": missing,
            "experience_years": candidate["experience_years"], "open_tasks": open_count, "open_points": open_points,
            "evidence_sources": evidence_sources or ["saved skill profile"],
            "evidence_details": evidence_details[:10], "explanation": explanation,
        })
    ranked.sort(key=lambda item: (item["at_capacity"], -item["allocation_score"], -item["compatibility"], item["open_tasks"], item["developer_id"]))
    ts = now_iso()
    for result in ranked:
        db.execute(
            "INSERT INTO task_matches(task_id,developer_id,compatibility,explanation,ranked_at) VALUES(?,?,?,?,?)",
            (task_id, result["developer_id"], result["compatibility"], result["explanation"], ts),
        )
    return ranked


async def _local_embedding(text: str) -> Optional[list[float]]:
    try:
        async with httpx.AsyncClient(timeout=min(MODEL_TIMEOUT, 8.0), trust_env=False) as client:
            response = await client.post(
                f"http://127.0.0.1:{EMBED_MODEL[1]}/api/embeddings",
                json={"model": EMBED_MODEL[0], "prompt": text},
            )
            if response.status_code == 404:
                response = await client.post(
                    f"http://127.0.0.1:{EMBED_MODEL[1]}/api/embed",
                    json={"model": EMBED_MODEL[0], "input": text},
                )
            response.raise_for_status()
            data = response.json()
            vector = data.get("embedding")
            if not vector and "embeddings" in data and data["embeddings"]:
                vector = data["embeddings"][0]
            return [float(x) for x in vector] if isinstance(vector, list) and vector else None
    except Exception:
        return None


def _cosine_vectors(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_l = math.sqrt(sum(a * a for a in left))
    norm_r = math.sqrt(sum(b * b for b in right))
    return dot / (norm_l * norm_r) if norm_l and norm_r else 0.0


async def rank_task_matches_with_model(db, task_id: int) -> tuple[list[dict], bool, bool]:
    ranked = rank_task_matches(db, task_id)
    task = _task_row(db, task_id)
    req_rows = db.execute("SELECT skill FROM task_requirements WHERE task_id=?", (task_id,)).fetchall()
    if not ranked or not req_rows:
        return ranked, False, False
    candidates = []
    for item in ranked:
        manual = db.execute(
            "SELECT skill,proficiency FROM developer_skills WHERE user_id=?", (item["developer_id"],)
        ).fetchall()
        evidence = [f"{row['skill']} proficiency {row['proficiency']} of 5" for row in manual]
        candidates.append((item, "; ".join(evidence)))
    requirement_text = f"Task role: {task['role']}. Title: {task['title']}. Required skills: " + ", ".join(r["skill"] for r in req_rows)
    vectors = await asyncio.gather(
        _local_embedding(requirement_text),
        *(_local_embedding("Developer evidence: " + evidence) for _, evidence in candidates),
    )
    bge_used = bool(vectors[0] and all(vector for vector in vectors[1:]))
    if bge_used:
        updated = []
        for (item, _), vector in zip(candidates, vectors[1:]):
            item = dict(item)
            item["compatibility"] = round(_cosine_vectors(vectors[0], vector) * 100, 2)
            item["explanation"] = f"{EMBED_MODEL[0]} embedding cosine similarity over saved manual skills; matched skills: " + ", ".join(item["matched_skills"] or ["semantic skill evidence"])
            db.execute("UPDATE task_matches SET compatibility=?,explanation=?,ranked_at=? WHERE task_id=? AND developer_id=?",
                       (item["compatibility"], item["explanation"], now_iso(), task_id, item["developer_id"]))
            updated.append(item)
        updated.sort(key=lambda x: (x["at_capacity"], -_candidate_allocation_score(x["compatibility"], x["open_tasks"], x.get("open_points", 0), x["experience_years"]), -x["compatibility"], x["open_tasks"], x["developer_id"]))
    else:
        updated = ranked

    phi_used = False
    try:
        evidence_payload = [
            {"developer_id": item["developer_id"], "score": item["compatibility"],
             "skills": item["matched_skills"], "missing": item["missing_skills"],
             "sources": item["evidence_sources"],
             "experience_years": item["experience_years"], "open_tasks": item["open_tasks"]}
            for item in updated[:10]
        ]
        prompt = (
            "Return JSON only with key explanations, a list of {developer_id,reason}. "
            "Explain the fit using only supplied skills, evidence sources, and current workload. "
            "Do not change scores, invent skills, or infer seniority. "
            "Keep each reason under 180 characters and describe a concrete match or gap. Facts: " +
            json.dumps({"task": task["title"], "required_skills": [r["skill"] for r in req_rows],
                        "candidates": evidence_payload})
        )
        rationale = await _call_model(MATCH_MODEL[1], MATCH_MODEL[0], prompt)
        explanations = rationale.get("explanations", []) if isinstance(rationale, dict) else []
        by_id = {item["developer_id"]: item for item in updated}
        for explanation in explanations:
            if not isinstance(explanation, dict):
                continue
            candidate = by_id.get(explanation.get("developer_id"))
            reason = explanation.get("reason")
            if candidate and isinstance(reason, str) and reason.strip():
                candidate["explanation"] += f"; {MATCH_MODEL[0]} evidence rationale: " + reason.strip()[:300]
                db.execute(
                    "UPDATE task_matches SET explanation=?,ranked_at=? WHERE task_id=? AND developer_id=?",
                    (candidate["explanation"], now_iso(), task_id, candidate["developer_id"]),
                )
                phi_used = True
    except Exception:
        pass
    return updated, bge_used, phi_used


def auto_assign_task(db, task_id: int, actor_user_id: int, respect_override: bool = True,
                     ranked: Optional[list[dict]] = None) -> dict:
    task = _task_row(db, task_id)
    if respect_override and task["manual_override"]:
        return {"task_id": task_id, "status": "preserved", "assignment_type": task["assignment_type"]}
    if ranked is None:
        ranked = rank_task_matches(db, task_id, project_members_only=True)
    else:
        # Refresh live workload and restrict automatic assignment to project members.
        ranked = rank_task_matches(db, task_id, project_members_only=True) if any(m.get("compatibility", 0) > 0 for m in ranked) else ranked

    best_overall = ranked[0] if ranked else None
    rec_id = best_overall["developer_id"] if best_overall and best_overall["compatibility"] > 0 else None
    rec_score = best_overall["compatibility"] if rec_id else None

    eligible = [
        m for m in ranked
        if m["compatibility"] >= MIN_AUTO_COMPATIBILITY and not m.get("at_capacity", False)
    ]
    chosen = eligible[0] if eligible else None
    ts = now_iso()
    if chosen:
        explanation = (
            f"AI Auto-Assigned ({chosen['compatibility']}% skill fit, workload score {chosen.get('allocation_score', chosen['compatibility'])}, "
            f"{chosen['open_tasks']} open tasks / {chosen.get('open_points', 0)} pts): {chosen['explanation']}"
        )[:600]
        if task["assigned_to"] != chosen["developer_id"] or task["assignment_type"] != "ai_assigned":
            db.execute("UPDATE task_assignments SET current=0 WHERE task_id=? AND current=1", (task_id,))
            db.execute(
                "INSERT INTO task_assignments(task_id,developer_id,match_score,explanation,assigned_by,assignment_method,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (task_id, chosen["developer_id"], chosen["compatibility"], explanation, actor_user_id, "ai_auto", ts),
            )
            db.execute(
                "INSERT INTO task_activity(task_id,actor_user_id,old_status,new_status,details,created_at) VALUES(?,?,?,?,?,?)",
                (task_id, actor_user_id, task["status"], task["status"],
                 f"AI auto-assigned to @{chosen['username']} ({chosen['compatibility']}% fit)", ts),
            )
        db.execute(
            "UPDATE tasks SET assigned_to=?, match_score=?, assignment_type='ai_assigned', manual_override=0, "
            "assignment_explanation=?, ai_recommended_developer_id=?, ai_recommended_score=? WHERE id=?",
            (chosen["developer_id"], chosen["compatibility"], explanation, rec_id, rec_score, task_id),
        )
        return {"task_id": task_id, "status": "ai_assigned", "developer_id": chosen["developer_id"],
                "username": chosen["username"], "compatibility": chosen["compatibility"]}

    reason = (
        "No eligible team member within sprint capacity (max 6 open tasks / 24 pts)."
        if ranked and any(m["compatibility"] >= MIN_AUTO_COMPATIBILITY for m in ranked)
        else "No available project team member with matching saved skills."
    )
    db.execute("UPDATE task_assignments SET current=0 WHERE task_id=? AND current=1", (task_id,))
    db.execute(
        "UPDATE tasks SET assigned_to=NULL, match_score=?, assignment_type='unassigned', manual_override=0, "
        "assignment_explanation=?, ai_recommended_developer_id=?, ai_recommended_score=? WHERE id=?",
        (rec_score, reason, rec_id, rec_score, task_id),
    )
    return {"task_id": task_id, "status": "unassigned", "reason": reason}


def build_allocation_summary(db, project_id: int, sprint_id: Optional[int] = None) -> dict:
    if sprint_id is not None:
        rows = db.execute(
            "SELECT t.id, t.title, t.role, t.story_points, t.status, t.assigned_to, t.match_score, "
            "t.assignment_type, t.manual_override, t.assignment_explanation, u.username, u.full_name "
            "FROM tasks t LEFT JOIN users u ON u.id=t.assigned_to WHERE t.sprint_id=? ORDER BY t.id",
            (sprint_id,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT t.id, t.title, t.role, t.story_points, t.status, t.assigned_to, t.match_score, "
            "t.assignment_type, t.manual_override, t.assignment_explanation, u.username, u.full_name "
            "FROM tasks t JOIN sprints s ON s.id=t.sprint_id LEFT JOIN users u ON u.id=t.assigned_to "
            "WHERE s.project_id=? ORDER BY t.id",
            (project_id,),
        ).fetchall()
    total = len(rows)
    ai_cnt = sum(1 for r in rows if r["assignment_type"] == "ai_assigned")
    manual_cnt = sum(1 for r in rows if r["assignment_type"] == "manually_assigned" or (r["assigned_to"] and r["assignment_type"] != "ai_assigned"))
    unassigned_cnt = sum(1 for r in rows if not r["assigned_to"])
    dist_map: dict[int, dict] = {}
    for r in rows:
        if not r["assigned_to"]:
            continue
        did = r["assigned_to"]
        if did not in dist_map:
            dist_map[did] = {
                "developer_id": did, "username": r["username"], "full_name": r["full_name"] or r["username"],
                "assigned_tasks": 0, "assigned_points": 0, "scores": [],
            }
        dist_map[did]["assigned_tasks"] += 1
        dist_map[did]["assigned_points"] += int(r["story_points"] or 0)
        if r["match_score"] is not None:
            dist_map[did]["scores"].append(float(r["match_score"]))
    distribution = []
    for item in dist_map.values():
        scores = item.pop("scores")
        item["avg_compatibility"] = round(sum(scores) / len(scores), 1) if scores else None
        distribution.append(item)
    distribution.sort(key=lambda x: (-x["assigned_tasks"], -x["assigned_points"], x["developer_id"]))
    notice = None
    if unassigned_cnt > 0:
        notice = f"{unassigned_cnt} task(s) left unassigned — review team capacity or assign manually."
    return {
        "total_tasks": total,
        "ai_assigned_count": ai_cnt,
        "manually_assigned_count": manual_cnt,
        "unassigned_count": unassigned_cnt,
        "developer_distribution": distribution,
        "notice": notice,
    }


def auto_assign_sprint_tasks(db, sprint_id: int, actor_user_id: int) -> dict:
    sprint = db.execute("SELECT project_id FROM sprints WHERE id=?", (sprint_id,)).fetchone()
    if not sprint:
        raise HTTPException(404, "Sprint not found.")
    tasks = db.execute(
        "SELECT id FROM tasks WHERE sprint_id=? AND status!='done' ORDER BY story_points DESC, id ASC",
        (sprint_id,),
    ).fetchall()
    for row in tasks:
        auto_assign_task(db, row["id"], actor_user_id, respect_override=True)
    return build_allocation_summary(db, sprint["project_id"], sprint_id)


@app.get("/api/developers")
def list_developers(user: dict = Depends(current_user), db=Depends(get_db)):
    rows = db.execute(
        "SELECT u.id,u.username,u.role,p.full_name,p.experience_years,p.availability, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.assigned_to=u.id AND t.status!='done') AS open_tasks, "
        "(SELECT COALESCE(SUM(t.story_points),0) FROM tasks t WHERE t.assigned_to=u.id AND t.status!='done') AS open_points "
        "FROM users u JOIN developer_profiles p ON p.user_id=u.id "
        "WHERE u.role IN ('developer','qa_tester') ORDER BY u.id"
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["skills"] = [dict(s) for s in db.execute(
            "SELECT skill,proficiency,source,evidence FROM developer_skills WHERE user_id=? ORDER BY skill",
            (row["id"],),
        ).fetchall()]
        result.append(item)
    return result


@app.put("/api/developers/me/profile")
def update_developer_profile(body: DeveloperProfileIn, user: dict = Depends(current_user), db=Depends(get_db)):
    if user["role"] not in ("developer", "qa_tester", "admin"):
        raise HTTPException(403, "Only developers and QA testers can manage a skill profile.")
    save_profile(
        db, user["id"], body.full_name, body.experience_years,
        body.availability, body.skills, body.github_username,
    )
    return {"ok": True, "skills": body.skills, "github_username": body.github_username}


@app.post("/api/developers/me/github-sync")
async def sync_github_skills(body: GithubSkillSyncIn, user: dict = Depends(current_user), db=Depends(get_db)):
    if user["role"] not in ("developer", "qa_tester", "admin"):
        raise HTTPException(403, "Only developers and QA testers can import GitHub skill evidence.")

    username = body.github_username
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "SprintOpsAI"}
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, headers=headers) as client:
            profile_response = await client.get(f"https://api.github.com/users/{username}")
            if profile_response.status_code == 404:
                raise HTTPException(404, "Public GitHub profile not found.")
            if profile_response.status_code in (403, 429):
                raise HTTPException(429, "GitHub API rate limit reached. Try again later.")
            profile_response.raise_for_status()
            profile = profile_response.json()
            if profile.get("type") != "User":
                raise HTTPException(422, "Enter a GitHub user account, not an organization.")
            repos_response = await client.get(
                f"https://api.github.com/users/{username}/repos",
                params={"per_page": 100, "sort": "updated", "type": "owner"},
            )
            if repos_response.status_code in (403, 429):
                raise HTTPException(429, "GitHub API rate limit reached. Try again later.")
            repos_response.raise_for_status()
            repositories = repos_response.json()
            if not isinstance(repositories, list):
                raise HTTPException(502, "GitHub returned an unexpected repository response.")
    except HTTPException:
        raise
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"GitHub API returned HTTP {exc.response.status_code}.")
    except (httpx.RequestError, ValueError):
        raise HTTPException(502, "Could not reach GitHub. Please try again.")

    public_repositories = [
        item for item in repositories
        if isinstance(item, dict) and not item.get("fork") and not item.get("archived") and not item.get("private")
    ]
    skill_evidence = extract_github_skills(public_repositories)
    canonical_username = str(profile.get("login") or username)

    profile_row = db.execute(
        "SELECT user_id FROM developer_profiles WHERE user_id=?", (user["id"],)
    ).fetchone()
    if profile_row:
        db.execute(
            "UPDATE developer_profiles SET github_username=?,updated_at=? WHERE user_id=?",
            (canonical_username, now_iso(), user["id"]),
        )
    else:
        save_profile(db, user["id"], user.get("full_name") or user["username"],
                     github_username=canonical_username)

    db.execute("DELETE FROM developer_skills WHERE user_id=? AND source='github'", (user["id"],))
    if skill_evidence:
        for skill, repo_names in skill_evidence.items():
            proficiency = min(4, 2 + int(len(repo_names) >= 2) + int(len(repo_names) >= 5))
            evidence = "Public GitHub repositories: " + ", ".join(repo_names[:5])
            db.execute(
                "INSERT OR IGNORE INTO developer_skills(user_id,skill,proficiency,source,evidence,created_at) "
                "VALUES(?,?,?,'github',?,?)",
                (user["id"], skill, proficiency, evidence, now_iso()),
            )

    return {
        "github_username": canonical_username,
        "profile_url": f"https://github.com/{canonical_username}",
        "repository_count": len(public_repositories),
        "imported_count": len(skill_evidence),
        "skills": sorted(skill_evidence),
        "message": "Imported evidence from public repository languages and recognized topics. It is not a verified proficiency score.",
    }


@app.get("/api/tasks/{task_id}/matches")
async def get_task_matches(task_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user)
    return top_two_developer_matches((await rank_task_matches_with_model(db, task_id))[0])


@app.post("/api/tasks/{task_id}/assign")
def assign_task(task_id: int, body: TaskAssignIn, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user, manager_only=True)
    developer = db.execute(
        "SELECT u.id,u.username,u.role,p.availability FROM users u JOIN developer_profiles p ON p.user_id=u.id "
        "WHERE u.id=? AND u.role IN ('developer','qa_tester')", (body.developer_id,),
    ).fetchone()
    if not developer or developer["availability"] != "available":
        raise HTTPException(409, "The selected developer is not currently available.")
    db.execute(
        "INSERT OR IGNORE INTO project_members(project_id,user_id,added_by,created_at) VALUES(?,?,?,?)",
        (task["project_id"], body.developer_id, user["id"], now_iso()),
    )
    match = db.execute(
        "SELECT compatibility,explanation FROM task_matches WHERE task_id=? AND developer_id=?",
        (task_id, body.developer_id),
    ).fetchone()
    if not match:
        rank_task_matches(db, task_id)
        match = db.execute(
            "SELECT compatibility,explanation FROM task_matches WHERE task_id=? AND developer_id=?",
            (task_id, body.developer_id),
        ).fetchone()
    compat = match["compatibility"] if match else 0.0
    explanation = (match["explanation"] if match else "Manual assignment by project manager.")
    ts = now_iso()
    db.execute("UPDATE task_assignments SET current=0 WHERE task_id=? AND current=1", (task_id,))
    db.execute(
        "INSERT INTO task_assignments(task_id,developer_id,match_score,explanation,assigned_by,assignment_method,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (task_id, body.developer_id, compat, explanation, user["id"], "manual", ts),
    )
    db.execute(
        "UPDATE tasks SET assigned_to=?,match_score=?,assignment_type='manually_assigned',manual_override=1,"
        "assignment_explanation=? WHERE id=?",
        (body.developer_id, compat, f"Manually assigned by {user['username']}: {explanation}"[:600], task_id),
    )
    db.execute(
        "INSERT INTO task_activity(task_id,actor_user_id,old_status,new_status,details,created_at) VALUES(?,?,?,?,?,?)",
        (task_id, user["id"], task["status"], task["status"],
         f"Manually assigned to @{developer['username']} ({compat}% match)", ts),
    )
    return {"task_id": task_id, "developer_id": body.developer_id, "username": developer["username"],
            "compatibility": compat, "explanation": explanation,
            "assignment_type": "manually_assigned", "manual_override": True}


@app.post("/api/tasks/{task_id}/reset-ai")
async def reset_task_to_ai(task_id: int, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user, manager_only=True)
    ranked, _, _ = await rank_task_matches_with_model(db, task_id)
    outcome = auto_assign_task(db, task_id, user["id"], respect_override=False, ranked=ranked)
    return outcome


@app.post("/api/projects/{project_id}/auto-assign")
async def auto_assign_project(project_id: int, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    _project_for_user(db, project_id, user, manager_only=True)
    sprint = db.execute("SELECT id FROM sprints WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    if not sprint:
        raise HTTPException(400, "Generate a sprint plan before running automatic task allocation.")
    tasks = db.execute(
        "SELECT id FROM tasks WHERE sprint_id=? AND status!='done' AND manual_override=0 ORDER BY story_points DESC, id ASC",
        (sprint["id"],),
    ).fetchall()
    for row in tasks:
        ranked, _, _ = await rank_task_matches_with_model(db, row["id"])
        auto_assign_task(db, row["id"], user["id"], respect_override=True, ranked=ranked)
    return build_allocation_summary(db, project_id, sprint["id"])


@app.get("/api/projects/{project_id}/allocation-summary")
def get_allocation_summary(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    sprint = db.execute("SELECT id FROM sprints WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    return build_allocation_summary(db, project_id, sprint["id"] if sprint else None)


@app.get("/api/projects/{project_id}/activity")
def project_activity(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    task_events = db.execute(
        "SELECT a.id, 'task' AS kind, t.title AS subject, a.details, u.username AS actor, a.created_at "
        "FROM task_activity a JOIN tasks t ON t.id=a.task_id JOIN sprints s ON s.id=t.sprint_id "
        "JOIN users u ON u.id=a.actor_user_id WHERE s.project_id=? ORDER BY a.id DESC LIMIT 15",
        (project_id,),
    ).fetchall()
    rem_events = db.execute(
        "SELECT r.id, 'remediation' AS kind, 'Risk Remediation' AS subject, r.details, u.username AS actor, r.created_at "
        "FROM remediation_activities r JOIN risk_alerts al ON al.id=r.risk_alert_id "
        "JOIN users u ON u.id=r.actor_user_id WHERE al.project_id=? ORDER BY r.id DESC LIMIT 10",
        (project_id,),
    ).fetchall()
    items = [dict(r) for r in task_events] + [dict(r) for r in rem_events]
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items[:20]


def maybe_generate_release_notes_for_completed_sprint(db, project_id: int, sprint_id: int,
                                                       actor_user_id: int) -> Optional[dict]:
    sprint = db.execute(
        "SELECT * FROM sprints WHERE id=? AND project_id=?", (sprint_id, project_id)
    ).fetchone()
    if not sprint:
        return None
    counts = db.execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN status!='done' THEN 1 ELSE 0 END) AS unfinished "
        "FROM tasks WHERE sprint_id=?",
        (sprint_id,),
    ).fetchone()
    if not counts or not counts["total"] or counts["unfinished"]:
        return None
    project = db.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
    if not project:
        return None
    tasks = [dict(row) for row in db.execute(
        "SELECT title,description,role,story_points,acceptance_criteria FROM tasks "
        "WHERE sprint_id=? AND status='done' ORDER BY id",
        (sprint_id,),
    ).fetchall()]
    content = make_release_notes(project["name"], sprint, tasks)
    existing = db.execute(
        "SELECT id FROM release_notes WHERE project_id=? AND sprint_id=? ORDER BY id DESC LIMIT 1",
        (project_id, sprint_id),
    ).fetchone()
    if existing:
        note_id = existing["id"]
        db.execute(
            "UPDATE release_notes SET content=?,created_by=?,created_at=? WHERE id=?",
            (content, actor_user_id, now_iso(), note_id),
        )
    else:
        note_id = db.execute(
            "INSERT INTO release_notes(project_id,sprint_id,content,created_by,created_at) VALUES(?,?,?,?,?)",
            (project_id, sprint_id, content, actor_user_id, now_iso()),
        ).lastrowid
    return {"id": note_id, "sprint_id": sprint_id, "content": content, "task_count": len(tasks)}

@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, body: TaskUpdateIn, user: dict = Depends(current_user), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user)
    manager = user["role"] in MANAGERS
    if not manager and (task["assigned_to"] != user["id"] or user["role"] not in ("developer", "qa_tester")):
        raise HTTPException(403, "You may only update tasks assigned to your account.")
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Provide at least one task field to update.")
    if "status" in changes:
        status = changes["status"]
        if status not in KANBAN_TRANSITIONS:
            raise HTTPException(422, "Invalid task status.")
        if status != task["status"] and status not in KANBAN_TRANSITIONS[task["status"]]:
            raise HTTPException(409, f"Task cannot move from {task['status']} to {status}.")
    if "role" in changes and changes["role"] not in ("Frontend", "Backend", "QA"):
        raise HTTPException(422, "Role must be Frontend, Backend or QA.")
    if "story_points" in changes and changes["story_points"] not in FIB:
        raise HTTPException(422, "Story points must be 1, 2, 3, 5, or 8.")
    for field in ("title", "description", "acceptance_criteria"):
        if field in changes and isinstance(changes[field], str):
            changes[field] = changes[field].strip()
    if "title" in changes and not 1 <= len(changes["title"]) <= 200:
        raise HTTPException(422, "Title must be 1-200 characters.")
    if "required_skills" in changes:
        if not isinstance(changes["required_skills"], list) or len(changes["required_skills"]) > 20:
            raise HTTPException(422, "Provide up to 20 required skills.")
        skills = list(dict.fromkeys(_canonical_skill(s) for s in changes["required_skills"] if isinstance(s, str) and s.strip()))
        changes.pop("required_skills")
        db.execute("DELETE FROM task_requirements WHERE task_id=?", (task_id,))
        for skill in skills:
            db.execute("INSERT INTO task_requirements(task_id,skill,weight) VALUES(?,?,1)", (task_id, skill))
        db.execute("UPDATE tasks SET required_skills=? WHERE id=?", (json.dumps(skills), task_id))
    if changes:
        assignments = ",".join(f"{key}=?" for key in changes)
        db.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*changes.values(), task_id))
    if "status" in changes and changes["status"] != task["status"]:
        db.execute(
            "INSERT INTO task_activity(task_id,actor_user_id,old_status,new_status,details,created_at) VALUES(?,?,?,?,?,?)",
            (task_id, user["id"], task["status"], changes["status"], "Kanban/task status update", now_iso()),
        )
    automatic_release_notes = None
    if changes.get("status") == "done" and changes.get("status") != task["status"]:
        automatic_release_notes = maybe_generate_release_notes_for_completed_sprint(
            db, task["project_id"], task["sprint_id"], user["id"]
        )
    updated = _task_row(db, task_id)
    return {"id": task_id, "title": updated["title"], "status": updated["status"],
            "story_points": updated["story_points"],
            "automatic_release_notes": automatic_release_notes}


@app.post("/api/tasks/{task_id}/bugs", status_code=201)
def report_task_bug(task_id: int, body: BugReportIn,
                    user: dict = Depends(current_user), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user)
    bug_id = db.execute(
        "INSERT INTO task_bugs(task_id,reporter_user_id,title,description,created_at) VALUES(?,?,?,?,?)",
        (task_id, user["id"], body.title, body.description, now_iso()),
    ).lastrowid
    return {"id": bug_id, "task_id": task_id, "status": "open"}


@app.get("/api/tasks/{task_id}/bugs")
def list_task_bugs(task_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    task = _task_row(db, task_id)
    _project_for_user(db, task["project_id"], user)
    return [dict(row) for row in db.execute(
        "SELECT b.*,u.username AS reporter FROM task_bugs b JOIN users u ON u.id=b.reporter_user_id "
        "WHERE b.task_id=? ORDER BY b.id DESC", (task_id,),
    ).fetchall()]


@app.get("/api/projects/{project_id}/srs")
def project_srs(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    rows = db.execute(
        "SELECT id, status, created_at FROM srs_documents WHERE project_id = ? ORDER BY id DESC", (project_id,)
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/srs/{srs_id}/download")
def download_srs(srs_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    row = db.execute("SELECT content,project_id FROM srs_documents WHERE id = ?", (srs_id,)).fetchone()
    if not row:
        raise HTTPException(404, "SRS document not found.")
    _project_for_user(db, row["project_id"], user)
    return PlainTextResponse(
        row["content"], media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="srs_{srs_id}.md"'},
    )


def build_srs_pdf(project_name: str, requirement: str, architecture: dict, tasks: list,
                  status: str, generated_at: str, used_fallback: bool) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.graphics.shapes import Drawing, Line, Polygon, Rect, String
        from reportlab.platypus import (PageBreak, Paragraph, Preformatted, SimpleDocTemplate,
                                        Spacer, Table, TableStyle)
        from xml.sax.saxutils import escape
    except ImportError as exc:
        raise HTTPException(503, "PDF export is unavailable. Install the project dependencies and restart the server.") from exc

    buffer = io.BytesIO()
    page_width, _ = A4
    accent = colors.HexColor("#0052CC")
    ink = colors.HexColor("#091E42")
    muted = colors.HexColor("#5E6C84")
    line = colors.HexColor("#DFE1E6")
    pale = colors.HexColor("#F4F5F7")
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="SrsTitle", parent=styles["Title"], fontName="Helvetica-Bold",
                              fontSize=24, leading=30, alignment=0, textColor=ink, spaceAfter=6))
    styles.add(ParagraphStyle(name="SrsEyebrow", parent=styles["Normal"], fontName="Helvetica-Bold",
                              fontSize=8.5, leading=11, textColor=accent, spaceAfter=6))
    styles.add(ParagraphStyle(name="SrsH1", parent=styles["Heading1"], fontName="Helvetica-Bold",
                              fontSize=14.5, leading=19, textColor=accent, spaceBefore=14, spaceAfter=7,
                              keepWithNext=True))
    styles.add(ParagraphStyle(name="SrsH2", parent=styles["Heading2"], fontName="Helvetica-Bold",
                              fontSize=10, leading=13, textColor=accent, spaceBefore=9, spaceAfter=5,
                              keepWithNext=True))
    styles.add(ParagraphStyle(name="SrsBody", parent=styles["BodyText"], fontName="Helvetica",
                              fontSize=9.3, leading=14, textColor=ink, spaceAfter=6))
    styles.add(ParagraphStyle(name="SrsSmall", parent=styles["BodyText"], fontName="Helvetica",
                              fontSize=8, leading=11, textColor=muted))
    styles.add(ParagraphStyle(name="SrsCell", parent=styles["BodyText"], fontName="Helvetica",
                              fontSize=8, leading=10.5, textColor=ink))
    styles.add(ParagraphStyle(name="SrsBacklogCell", parent=styles["BodyText"], fontName="Helvetica",
                              fontSize=7.3, leading=9, textColor=ink, spaceAfter=0))
    styles.add(ParagraphStyle(name="SrsCode", parent=styles["Code"], fontName="Courier",
                              fontSize=7.2, leading=9, textColor=colors.HexColor("#27354d"),
                              backColor=pale, borderColor=line, borderWidth=0.5, borderPadding=7,
                              leftIndent=5, rightIndent=5, spaceBefore=3, spaceAfter=9))

    def para(value, style="SrsBody"):
        normalized = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
        return Paragraph(escape(normalized).replace("\n", "<br/>"), styles[style])

    def code(value):
        import textwrap
        normalized = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
        wrapped = "\n".join(
            part for line_text in normalized.split("\n")
            for part in (textwrap.wrap(line_text, width=100, break_long_words=True, break_on_hyphens=False) or [""])
        )
        return Preformatted(wrapped, styles["SrsCode"])

    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=17 * mm, leftMargin=17 * mm,
                            topMargin=19 * mm, bottomMargin=19 * mm,
                            title=f"SRS - {project_name}", author="SprintOps AI")
    story = [
        para("SPRINTOPS AI  |  DELIVERY DOCUMENT", "SrsEyebrow"),
        Paragraph(escape(project_name), styles["SrsTitle"]),
        para("Software Requirements Specification", "SrsH2"),
        para("A review-ready specification based on the submitted requirement, proposed architecture, and sprint plan.", "SrsBody"),
    ]
    meta = [
        [para("STATUS", "SrsEyebrow"), para("GENERATED", "SrsEyebrow"), para("GENERATION", "SrsEyebrow")],
        [para(status, "SrsCell"), para(generated_at, "SrsCell"),
         para("Deterministic fallback" if used_fallback else "Local AI-assisted draft", "SrsCell")],
    ]
    metadata = Table(meta, colWidths=[doc.width * .22, doc.width * .36, doc.width * .42])
    metadata.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), pale), ("BOX", (0, 0), (-1, -1), .6, line),
        ("INNERGRID", (0, 0), (-1, -1), .4, line), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story += [metadata, Spacer(1, 8),
              Paragraph("1. Purpose and scope", styles["SrsH1"]),
              para("This document turns the submitted feature request into a reviewable solution design and sprint plan. "
                   "Only the source requirement is treated as confirmed scope; proposed controls and assumptions need owner review."),
              Paragraph("2. Source requirement", styles["SrsH1"]), para(requirement)]

    endpoints = architecture.get("endpoints", [])
    story.append(Paragraph("3. Functional requirements", styles["SrsH1"]))
    if endpoints:
        fr_rows = [[para("ID", "SrsEyebrow"), para("BEHAVIOR", "SrsEyebrow")]]
        fr_rows.extend([para(f"FR-{index:02d}", "SrsCell"),
                        para(f"{item.get('method', '')} {item.get('path', '')} - {item.get('summary', '')}", "SrsCell")]
                       for index, item in enumerate(endpoints, 1))
        fr_table = Table(fr_rows, colWidths=[doc.width * .14, doc.width * .86], repeatRows=1, hAlign="LEFT")
        fr_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), pale), ("GRID", (0, 0), (-1, -1), .4, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(fr_table)
    elif tasks:
        story.extend(para(f"FR-{index:02d}: {item.get('title', '')} - {item.get('acceptance_criteria', '')}")
                     for index, item in enumerate(tasks, 1))
    else:
        story.append(para("Confirm user-visible behavior, roles, and failure outcomes before approving this draft."))

    story += [Paragraph("4. Proposed solution", styles["SrsH1"]),
              para(architecture.get("overview", "Architecture summary requires review."))]
    components = architecture.get("components", [])
    if components:
        story.append(Paragraph("Architecture components", styles["SrsH2"]))
        rows = [[para("COMPONENT", "SrsEyebrow"), para("RESPONSIBILITY", "SrsEyebrow")]]
        rows.extend([para(item.get("name"), "SrsCell"), para(item.get("responsibility"), "SrsCell")] for item in components)
        table = Table(rows, colWidths=[doc.width * .31, doc.width * .69], repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), pale), ("GRID", (0, 0), (-1, -1), .4, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story += [table, Spacer(1, 6)]

    story.append(Paragraph("5. Assumptions and decisions to confirm", styles["SrsH1"]))
    story.extend(para("- " + item) for item in architecture.get("assumptions", []) or
                 ["Confirm unresolved product rules, access roles, retention, and service targets during review."])
    story.append(Paragraph("6. Security and quality considerations", styles["SrsH1"]))
    story.append(Paragraph("Security controls", styles["SrsH2"]))
    story.extend(para("- " + item) for item in architecture.get("security_considerations", []) or
                 ["Apply least privilege, validate writes, and avoid logging secrets or sensitive values."])
    story.append(Paragraph("Quality targets to confirm", styles["SrsH2"]))
    story.append(para("These are review prompts, not measured or approved service-level commitments.", "SrsSmall"))
    story.extend(para("- " + item) for item in [
        "Agree availability and recovery objectives with the service owner.",
        "Define expected load and response-time targets, then benchmark the deployed system.",
        "Record actionable errors and operational events without exposing credentials or personal data.",
        "Verify accessibility, supported devices, backup retention, and recovery procedures.",
    ])

    story += [PageBreak(), Paragraph("7. Relational data model", styles["SrsH1"]),
              para("Review the generated schema and verify it against the production database engine before deployment.", "SrsSmall"),
              code(architecture.get("ddl", "-- No schema was generated.")),
              Paragraph("8. API contract", styles["SrsH1"])]
    endpoint_rows = [[para("METHOD", "SrsEyebrow"), para("PATH", "SrsEyebrow"), para("PURPOSE", "SrsEyebrow")]]
    endpoint_rows.extend([para(item.get("method"), "SrsCell"), para(item.get("path"), "SrsCell"),
                          para(item.get("summary"), "SrsCell")] for item in endpoints)
    if len(endpoint_rows) == 1:
        endpoint_rows.append([para("-", "SrsCell"), para("-", "SrsCell"), para("No endpoints supplied", "SrsCell")])
    endpoint_table = Table(endpoint_rows, colWidths=[doc.width * .16, doc.width * .34, doc.width * .50],
                           repeatRows=1, hAlign="LEFT")
    endpoint_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), pale), ("GRID", (0, 0), (-1, -1), .4, line),
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(endpoint_table)

    story += [Paragraph("9. End-to-end solution flow", styles["SrsH1"]),
              para("Primary request path from the user interface through the application to persistent data.", "SrsSmall")]
    drawing_width = doc.width
    box_w, box_h, gap = drawing_width * .15, 46, drawing_width * .0475
    total_width = 5 * box_w + 4 * gap
    x0, y = (drawing_width - total_width) / 2, 58
    drawing = Drawing(drawing_width, 128)
    diagram_nodes = ["Customer / staff", "Web client", "REST API / access", "Feature services", "Data store"]
    for index, label in enumerate(diagram_nodes):
        x = x0 + index * (box_w + gap)
        drawing.add(Rect(x, y, box_w, box_h, rx=8, ry=8,
                         fillColor=pale if index not in (2, 3) else colors.HexColor("#e8e6ff"),
                         strokeColor=accent, strokeWidth=.8))
        words = label.split(" / ") if " / " in label else label.split(" ")
        if len(words) > 2:
            midpoint = max(1, len(words) // 2)
            first, second = " ".join(words[:midpoint]), " ".join(words[midpoint:])
            drawing.add(String(x + box_w / 2, y + 28, first, textAnchor="middle", fontName="Helvetica", fontSize=6.8, fillColor=ink))
            drawing.add(String(x + box_w / 2, y + 16, second, textAnchor="middle", fontName="Helvetica", fontSize=6.8, fillColor=ink))
        else:
            drawing.add(String(x + box_w / 2, y + 21, label, textAnchor="middle", fontName="Helvetica", fontSize=6.8, fillColor=ink))
        if index < len(diagram_nodes) - 1:
            start_x, end_x, center_y = x + box_w + 2, x + box_w + gap - 3, y + box_h / 2
            drawing.add(Line(start_x, center_y, end_x, center_y, strokeColor=muted, strokeWidth=1))
            drawing.add(Polygon([end_x - 4, center_y + 3, end_x, center_y, end_x - 4, center_y - 3],
                                fillColor=muted, strokeColor=muted))
    feature_names = [item.get("name", "") for item in components
                     if item.get("name") not in ("Web or mobile client", "REST API and access control", "Relational database")]
    drawing.add(String(8, 30, "Business modules: " + (", ".join(feature_names[:4]) if feature_names else "as described above"),
                       fontName="Helvetica", fontSize=7.4, fillColor=muted))
    story += [drawing, Spacer(1, 4), Paragraph("Mermaid source", styles["SrsH2"]),
              code(architecture.get("mermaid", "flowchart TD\nA[User] --> B[Application]")),
              Paragraph("10. Sprint backlog", styles["SrsH1"])]
    if tasks:
        backlog = [[para("ROLE", "SrsEyebrow"), para("TASK / ACCEPTANCE", "SrsEyebrow"), para("POINTS", "SrsEyebrow")]]
        for item in tasks:
            details = "<b>" + escape(str(item.get("title", ""))) + "</b><br/>" + escape(str(item.get("description", "")))
            if item.get("acceptance_criteria"):
                details += "<br/><font color='#65718a'><b>Done when:</b> " + escape(str(item["acceptance_criteria"])) + "</font>"
            backlog.append([para(item.get("role"), "SrsBacklogCell"), Paragraph(details, styles["SrsBacklogCell"]),
                            para(str(item.get("story_points", "")), "SrsBacklogCell")])
        backlog_table = Table(backlog, colWidths=[doc.width * .15, doc.width * .75, doc.width * .10],
                              repeatRows=1, hAlign="LEFT")
        backlog_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), pale), ("GRID", (0, 0), (-1, -1), .4, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5), ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(backlog_table)
    else:
        story.append(para("Sprint tasks are generated after the architecture is approved."))
    story += [Paragraph("11. Review gates", styles["SrsH1"]),
              para("Confirm assumptions and proposed quality targets; review access rules, data constraints, error handling, "
                   "and provider responsibilities; approve the architecture before implementation; verify every acceptance check before release."),
              Spacer(1, 8),
              para("AI-generated content can omit domain rules. Review with product, engineering, and QA owners before implementation or external distribution.", "SrsSmall")]

    def page_chrome(canvas, document):
        canvas.saveState()
        canvas.setStrokeColor(line)
        canvas.setLineWidth(.5)
        canvas.line(document.leftMargin, 14 * mm, page_width - document.rightMargin, 14 * mm)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(muted)
        canvas.drawString(document.leftMargin, 9 * mm, "SprintOps AI | Software Requirements Specification")
        canvas.drawRightString(page_width - document.rightMargin, 9 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=page_chrome, onLaterPages=page_chrome)
    return buffer.getvalue()


@app.get("/api/srs/{srs_id}/download.pdf")
def download_srs_pdf(srs_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    row = db.execute(
        "SELECT s.id,s.status,s.created_at,s.project_id,s.specification_id,p.name AS project_name, "
        "f.content AS requirement,a.architecture_json,a.used_fallback "
        "FROM srs_documents s JOIN projects p ON p.id=s.project_id "
        "LEFT JOIN feature_specifications f ON f.id=s.specification_id "
        "LEFT JOIN generated_architectures a ON a.specification_id=s.specification_id "
        "WHERE s.id=? ORDER BY a.id DESC LIMIT 1", (srs_id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "SRS document not found.")
    _project_for_user(db, row["project_id"], user)
    architecture = json.loads(row["architecture_json"]) if row["architecture_json"] else fallback_architecture(row["requirement"] or "")
    sprint = db.execute("SELECT id FROM sprints WHERE specification_id=? ORDER BY id DESC LIMIT 1",
                        (row["specification_id"],)).fetchone()
    tasks = []
    if sprint:
        tasks = [dict(task) for task in db.execute(
            "SELECT title,description,role,story_points,acceptance_criteria,status FROM tasks "
            "WHERE sprint_id=? ORDER BY CASE role WHEN 'Frontend' THEN 1 WHEN 'Backend' THEN 2 ELSE 3 END,id",
            (sprint["id"],),
        ).fetchall()]
    pdf = build_srs_pdf(row["project_name"], row["requirement"] or "No source requirement was saved.",
                        architecture, tasks, row["status"].title(), row["created_at"], bool(row["used_fallback"]))
    filename = re.sub(r"[^A-Za-z0-9_-]+", "-", row["project_name"]).strip("-")[:50] or "project"
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{filename}-SRS-{srs_id}.pdf"'
    })


# ----------------------------------------------------------------------------
# FR4/FR5: pull request risk, transparent assessment and remediation
# ----------------------------------------------------------------------------
def parse_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise HTTPException(422, "Timestamp must be ISO 8601.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def assess_sprint_risk(db, project_id: int, sprint_id: int) -> dict:
    sprint = db.execute(
        "SELECT * FROM sprints WHERE id=? AND project_id=?", (sprint_id, project_id)
    ).fetchone()
    if not sprint:
        raise HTTPException(404, "Sprint not found.")
    now = datetime.now(timezone.utc)
    prs = db.execute(
        "SELECT * FROM pull_requests WHERE sprint_id=? AND state='open' "
        "AND review_status IN ('pending','in_review','changes_requested') ORDER BY created_at",
        (sprint_id,),
    ).fetchall()
    waiting = []
    for pr in prs:
        assigned_at = parse_timestamp(pr["review_assigned_at"])
        hours = max(0.0, (now - assigned_at).total_seconds() / 3600.0)
        waiting.append({"id": pr["id"], "pr_number": pr["pr_number"], "title": pr["title"],
                        "hours_waiting": round(hours, 1), "stalled": hours > 48})
    stalled = [pr for pr in waiting if pr["stalled"]]
    unfinished_points = db.execute(
        "SELECT COALESCE(SUM(story_points),0) FROM tasks WHERE sprint_id=? AND status!='done'",
        (sprint_id,),
    ).fetchone()[0]
    end_day = datetime.fromisoformat(sprint["end_date"]).date()
    days_remaining = max(1, (end_day - now.date()).days)
    workload_pressure = min(30, int((unfinished_points / days_remaining) * 5))
    pending_pr_pressure = min(15, 5 * len(prs))
    stall_pressure = min(60, 60 * len(stalled))
    risk_score = min(100, 8 + stall_pressure + pending_pr_pressure + workload_pressure)
    factors = {
        "formula": "min(100, 8 + min(60, 60*stalled_pr_count) + min(15, 5*open_pending_pr_count) + min(30, floor(5*unfinished_story_points/days_remaining)))",
        "base": 8,
        "stalled_pr_count": len(stalled),
        "stalled_pr_pressure": stall_pressure,
        "open_pending_pr_count": len(prs),
        "pending_pr_pressure": pending_pr_pressure,
        "unfinished_story_points": unfinished_points,
        "days_remaining": days_remaining,
        "workload_pressure": workload_pressure,
        "waiting_pull_requests": waiting,
        "high_risk_threshold": 70,
    }
    assessed_at = now_iso()
    assessment_id = db.execute(
        "INSERT INTO risk_assessments(project_id,sprint_id,risk_score,factors_json,assessed_at) VALUES(?,?,?,?,?)",
        (project_id, sprint_id, risk_score, json.dumps(factors), assessed_at),
    ).lastrowid
    if risk_score > 70:
        bottleneck_pr = next((pr for pr in prs if pr["id"] == stalled[0]["id"]), None) if stalled else None
        if bottleneck_pr:
            task = db.execute("SELECT title FROM tasks WHERE id=?", (bottleneck_pr["task_id"],)).fetchone()
            entity = f"PR #{bottleneck_pr['pr_number']} waiting {stalled[0]['hours_waiting']}h (task: {task['title'] if task else 'removed task'})"
            task_id = bottleneck_pr["task_id"]
            pr_id = bottleneck_pr["id"]
        else:
            task = db.execute(
                "SELECT id,title FROM tasks WHERE sprint_id=? AND status!='done' ORDER BY story_points DESC,id LIMIT 1",
                (sprint_id,),
            ).fetchone()
            entity = f"Sprint workload bottleneck: {task['title'] if task else 'remaining sprint work'}"
            task_id = task["id"] if task else None
            pr_id = None
        existing = db.execute(
            "SELECT id FROM risk_alerts WHERE project_id=? AND sprint_id=? AND "
            "COALESCE(pull_request_id,0)=COALESCE(?,0) AND status='open' ORDER BY id DESC LIMIT 1",
            (project_id, sprint_id, pr_id),
        ).fetchone()
        if existing:
            db.execute("UPDATE risk_alerts SET risk_score=?,bottleneck_entity=? WHERE id=?",
                       (risk_score, entity, existing["id"]))
        else:
            db.execute(
                "INSERT INTO risk_alerts(project_id,sprint_id,task_id,pull_request_id,risk_score,bottleneck_entity,status) "
                "VALUES(?,?,?,?,?,?, 'open')",
                (project_id, sprint_id, task_id, pr_id, risk_score, entity),
            )
    else:
        db.execute(
            "UPDATE risk_alerts SET risk_score=?,status='resolved', "
            "remediation_action=COALESCE(remediation_action,'Risk recalculated below the high-risk threshold') "
            "WHERE project_id=? AND sprint_id=? AND status='open'",
            (risk_score, project_id, sprint_id),
        )
    return {"risk_score": risk_score, "high_risk": risk_score > 70, "factors": factors,
            "risk_source": "rule", "assessed_at": assessed_at, "assessment_id": assessment_id}


def _sync_risk_alerts_for_score(db, project_id: int, sprint_id: int, risk_score: int, factors: dict) -> None:
    if risk_score <= 70:
        db.execute(
            "UPDATE risk_alerts SET risk_score=?,status='resolved',"
            "remediation_action=COALESCE(remediation_action,'Risk recalculated below the 70% threshold') "
            "WHERE project_id=? AND sprint_id=? AND status='open'",
            (risk_score, project_id, sprint_id),
        )
        return
    stalled = next((pr for pr in factors.get("waiting_pull_requests", []) if pr.get("stalled")), None)
    if stalled:
        pr = db.execute("SELECT id,task_id,pr_number FROM pull_requests WHERE id=?", (stalled["id"],)).fetchone()
        task = db.execute("SELECT title FROM tasks WHERE id=?", (pr["task_id"],)).fetchone() if pr else None
        task_id = pr["task_id"] if pr else None
        pull_request_id = pr["id"] if pr else None
        entity = "PR #" + str(pr["pr_number"]) + " waiting " + str(stalled["hours_waiting"]) + "h" if pr else "Stalled pull request"
        if task:
            entity += " (task: " + task["title"] + ")"
    else:
        task = db.execute(
            "SELECT id,title FROM tasks WHERE sprint_id=? AND status!='done' ORDER BY story_points DESC,id LIMIT 1",
            (sprint_id,),
        ).fetchone()
        task_id = task["id"] if task else None
        pull_request_id = None
        entity = "Sprint workload bottleneck: " + (task["title"] if task else "remaining sprint work")
    existing = db.execute(
        "SELECT id FROM risk_alerts WHERE project_id=? AND sprint_id=? AND "
        "COALESCE(pull_request_id,0)=COALESCE(?,0) AND status='open' ORDER BY id DESC LIMIT 1",
        (project_id, sprint_id, pull_request_id),
    ).fetchone()
    if existing:
        db.execute("UPDATE risk_alerts SET risk_score=?,bottleneck_entity=? WHERE id=?",
                   (risk_score, entity, existing["id"]))
    else:
        db.execute(
            "INSERT INTO risk_alerts(project_id,sprint_id,task_id,pull_request_id,risk_score,bottleneck_entity,status) "
            "VALUES(?,?,?,?,?,?, 'open')",
            (project_id, sprint_id, task_id, pull_request_id, risk_score, entity),
        )


def _risk_recommendation(db, sprint_id: int, risk_score: int, factors: dict) -> str:
    waiting = sorted(factors.get("waiting_pull_requests", []), key=lambda item: item.get("hours_waiting", 0), reverse=True)
    stalled = next((item for item in waiting if item.get("stalled")), None)
    if risk_score > 70 and stalled:
        task = db.execute("SELECT title FROM tasks WHERE id=(SELECT task_id FROM pull_requests WHERE id=?)",
                          (stalled["id"],)).fetchone()
        task_name = task["title"] if task else stalled.get("title", "the linked task")
        return (f"Next: review or reassign PR #{stalled['pr_number']} for {task_name}; "
                f"it has waited {stalled['hours_waiting']} hours. Recalculate risk after the review is assigned.")[:400]
    if risk_score > 70:
        task = db.execute(
            "SELECT title,story_points FROM tasks WHERE sprint_id=? AND status!='done' ORDER BY story_points DESC,id LIMIT 1",
            (sprint_id,),
        ).fetchone()
        target = f"Start with '{task['title']}' ({task['story_points']} points). " if task else "Confirm the remaining sprint scope. "
        return (f"Next: {target}{factors['unfinished_story_points']} unfinished points remain over "
                f"{factors['days_remaining']} days; review scope, dependencies, and available capacity.")[:400]
    if waiting:
        oldest = waiting[0]
        return (f"Risk is below the 71% alert boundary. Keep PR #{oldest['pr_number']} moving; "
                f"it has waited {oldest['hours_waiting']} hours. Recheck the score after status changes.")[:400]
    return (f"Risk is below the 71% alert boundary. Keep daily task updates current and recheck after "
            f"workload changes; {factors['unfinished_story_points']} points remain across "
            f"{factors['days_remaining']} days.")[:400]


async def run_risk_agent(db, project_id: int, sprint_id: int) -> dict:
    result = assess_sprint_risk(db, project_id, sprint_id)
    prompt = (
        "Return JSON only with one key probability: a whole-number estimated percentage from 0 to 100 "
        "for missing this sprint deadline. Use only the measured sprint facts below; do not invent events, "
        "change the facts, or provide a generic recommendation. This estimate is uncalibrated and must not "
        "be represented as a measured guarantee. Facts: " + json.dumps(result["factors"])
    )
    model_score = None
    try:
        response = await _call_model(RISK_MODEL[1], RISK_MODEL[0], prompt)
        raw_probability = response.get("probability") if isinstance(response, dict) else None
        if isinstance(raw_probability, (int, float)) and not isinstance(raw_probability, bool) and 0 <= raw_probability <= 100:
            model_score = int(round(raw_probability))
    except Exception:
        pass
    if model_score is not None:
        result["risk_score"] = model_score
        result["high_risk"] = model_score > 70
        result["risk_source"] = f"{RISK_MODEL[0]}_model_estimate_uncalibrated"
        factors = dict(result["factors"])
        factors["rule_formula"] = factors.pop("formula", None)
        factors["score_method"] = "Uncalibrated model estimate; historical outcome validation is required."
        result["factors"] = factors
        db.execute(
            "UPDATE risk_assessments SET risk_score=?,risk_source=?,factors_json=? WHERE id=?",
            (model_score, result["risk_source"], json.dumps(factors), result["assessment_id"]),
        )
        _sync_risk_alerts_for_score(db, project_id, sprint_id, model_score, result["factors"])
        db.commit()
    result["model_used"] = model_score is not None
    result["recommendation_model_used"] = False
    result["recommendation_source"] = "measured_sprint_facts"
    result["recommendation"] = _risk_recommendation(db, sprint_id, result["risk_score"], result["factors"])
    return result


@app.post("/api/projects/{project_id}/pull-requests", status_code=201)
async def create_pull_request(project_id: int, body: PullRequestIn, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    task = _task_row(db, body.task_id)
    if task["project_id"] != project_id:
        raise HTTPException(404, "Task not found in this project.")
    if user["role"] not in MANAGERS and task["assigned_to"] != user["id"]:
        raise HTTPException(403, "Developers may only submit a pull request for their assigned task.")
    if task["status"] not in ("in_progress", "in_review"):
        raise HTTPException(409, "Move the task to In Progress before submitting a pull request.")
    if body.created_at and user["role"] not in MANAGERS:
        raise HTTPException(403, "Only managers can set a historical timestamp for demo PR data.")
    created = parse_timestamp(body.created_at).isoformat(timespec="seconds") if body.created_at else now_iso()
    sprint = db.execute("SELECT project_id FROM sprints WHERE id=?", (task["sprint_id"],)).fetchone()
    count = db.execute("SELECT COUNT(*) FROM pull_requests WHERE project_id=?", (project_id,)).fetchone()[0]
    pr_number = (body.pr_number or f"LOCAL-{count + 1}").strip()[:40]
    try:
        cur = db.execute(
            "INSERT INTO pull_requests(project_id,sprint_id,task_id,pr_number,title,state,review_status,created_at,review_assigned_at,reviewer_id,is_demo) "
            "VALUES(?,?,?,?,?,'open','pending',?,?,?,?)",
            (project_id, task["sprint_id"], task["id"], pr_number, body.title, created, created,
             task["assigned_to"], int(user["role"] in MANAGERS)),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That PR identifier already exists in this project.")
    db.execute("UPDATE tasks SET status='in_review' WHERE id=? AND status='in_progress'", (task["id"],))
    risk = await run_risk_agent(db, project_id, task["sprint_id"])
    db.commit()
    return {"id": cur.lastrowid, "pr_number": pr_number, "task_id": task["id"], "risk": risk}


@app.get("/api/projects/{project_id}/pull-requests")
def list_pull_requests(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    rows = db.execute(
        "SELECT pr.*,u.username AS reviewer,t.title AS task_title FROM pull_requests pr "
        "JOIN tasks t ON t.id=pr.task_id LEFT JOIN users u ON u.id=pr.reviewer_id "
        "WHERE pr.project_id=? ORDER BY pr.id DESC", (project_id,),
    ).fetchall()
    result = []
    now = datetime.now(timezone.utc)
    for row in rows:
        item = dict(row)
        item["hours_waiting"] = round(max(0, (now - parse_timestamp(row["review_assigned_at"])).total_seconds() / 3600), 1) if row["state"] == "open" else 0
        item["source"] = "demonstration record" if row["is_demo"] else "manually entered PR record"
        result.append(item)
    return result


@app.patch("/api/pull-requests/{pull_request_id}/review")
async def update_pull_request_review(pull_request_id: int, body: PullRequestReviewIn,
                                     user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    pr = db.execute("SELECT * FROM pull_requests WHERE id=?", (pull_request_id,)).fetchone()
    if not pr:
        raise HTTPException(404, "Pull request not found.")
    _project_for_user(db, pr["project_id"], user, manager_only=True)
    reviewer_id = body.reviewer_id if body.reviewer_id is not None else pr["reviewer_id"]
    if reviewer_id is not None:
        reviewer = db.execute("SELECT id,role FROM users WHERE id=?", (reviewer_id,)).fetchone()
        if not reviewer or reviewer["role"] not in ("developer", "qa_tester"):
            raise HTTPException(422, "Reviewer must be a developer or QA tester.")
    reviewed_at = now_iso() if body.review_status == "approved" else None
    assigned_at = now_iso() if body.review_status == "in_review" or reviewer_id != pr["reviewer_id"] else pr["review_assigned_at"]
    db.execute(
        "UPDATE pull_requests SET review_status=?,reviewer_id=?,review_assigned_at=?,reviewed_at=? WHERE id=?",
        (body.review_status, reviewer_id, assigned_at, reviewed_at, pull_request_id),
    )
    if body.review_status == "approved":
        db.execute("UPDATE pull_requests SET state='merged' WHERE id=?", (pull_request_id,))
    risk = await run_risk_agent(db, pr["project_id"], pr["sprint_id"])
    return {"id": pull_request_id, "risk": risk}


@app.post("/api/projects/{project_id}/risk/assess")
async def assess_project_risk(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    sprint = db.execute("SELECT id FROM sprints WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    if not sprint:
        raise HTTPException(400, "Generate a sprint plan before running Risk Radar.")
    return await run_risk_agent(db, project_id, sprint["id"])


@app.get("/api/projects/{project_id}/risk/latest")
def latest_risk(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    row = db.execute(
        "SELECT * FROM risk_assessments WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["factors"] = json.loads(result.pop("factors_json"))
    result["high_risk"] = result["risk_score"] > 70
    return result


@app.post("/api/projects/{project_id}/simulate-stall", status_code=201)
def simulate_stall(project_id: int, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    """Creates a clearly labelled local demonstration PR with a 72-hour review delay."""
    _project_for_user(db, project_id, user)
    task = db.execute(
        "SELECT t.* FROM tasks t JOIN sprints s ON s.id = t.sprint_id "
        "WHERE s.project_id = ? AND t.status != 'done' ORDER BY t.story_points DESC, t.id LIMIT 1",
        (project_id,),
    ).fetchone()
    if not task:
        raise HTTPException(400, "Generate a sprint plan first. There are no open tasks.")
    existing = db.execute(
        "SELECT id FROM pull_requests WHERE task_id=? AND state='open' AND review_status IN ('pending','in_review')",
        (task["id"],),
    ).fetchone()
    if existing:
        raise HTTPException(409, "This task already has an open pull request.")
    created = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat(timespec="seconds")
    db.execute("UPDATE tasks SET status='in_review' WHERE id=?", (task["id"],))
    pr_number = f"DEMO-{task['id']}"
    pr_id = db.execute(
        "INSERT INTO pull_requests(project_id,sprint_id,task_id,pr_number,title,state,review_status,created_at,review_assigned_at,reviewer_id,is_demo) "
        "VALUES(?,?,?,?,?,'open','pending',?,?,?,1)",
        (project_id, task["sprint_id"], task["id"], pr_number, f"Demonstration PR for {task['title']}", created, created, task["assigned_to"]),
    ).lastrowid
    risk = assess_sprint_risk(db, project_id, task["sprint_id"])
    alert = db.execute("SELECT id FROM risk_alerts WHERE pull_request_id=? AND status='open' ORDER BY id DESC LIMIT 1", (pr_id,)).fetchone()
    return {"id": alert["id"] if alert else None, "pull_request_id": pr_id, "risk_score": risk["risk_score"], "task_id": task["id"]}


@app.get("/api/projects/{project_id}/risk-alerts")
def list_alerts(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    rows = db.execute(
        "SELECT a.*,pr.pr_number,pr.review_status,pr.review_assigned_at "
        "FROM risk_alerts a LEFT JOIN pull_requests pr ON pr.id=a.pull_request_id "
        "WHERE a.project_id=? ORDER BY a.id DESC", (project_id,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/risk-alerts/{alert_id}/remediate")
async def remediate(alert_id: int, user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    alert = db.execute("SELECT * FROM risk_alerts WHERE id = ?", (alert_id,)).fetchone()
    if not alert:
        raise HTTPException(404, "Alert not found.")
    _project_for_user(db, alert["project_id"], user, manager_only=True)
    if alert["status"] != "open":
        raise HTTPException(409, "This alert has already been resolved.")
    task = _task_row(db, alert["task_id"]) if alert["task_id"] else None
    if not task:
        raise HTTPException(404, "The task for this alert no longer exists.")
    candidates = [m for m in rank_task_matches(db, task["id"])
                  if m["developer_id"] != task["assigned_to"] and m["compatibility"] > 0]
    dev = candidates[0] if candidates else None
    can_split = task["story_points"] in SPLIT_MAP
    if not dev and not can_split:
        raise HTTPException(409, "No available developer with matching skills was found, and the ticket is too small to split.")

    risk_before = alert["risk_score"]
    risk_after = risk_before
    actions = []
    new_task_id = None

    if dev:
        match = db.execute("SELECT compatibility,explanation FROM task_matches WHERE task_id=? AND developer_id=?",
                           (task["id"], dev["developer_id"])).fetchone()
        db.execute("UPDATE task_assignments SET current=0 WHERE task_id=? AND current=1", (task["id"],))
        db.execute(
            "INSERT INTO task_assignments(task_id,developer_id,match_score,explanation,assigned_by,assignment_method,created_at) VALUES(?,?,?,?,?,?,?)",
            (task["id"], dev["developer_id"], match["compatibility"], match["explanation"], user["id"], "remediation", now_iso()),
        )
        db.execute(
            "UPDATE tasks SET assigned_to=?,match_score=?,assignment_type='manually_assigned',manual_override=1 WHERE id=?",
            (dev["developer_id"], match["compatibility"], task["id"]),
        )
        if alert["pull_request_id"]:
            db.execute("UPDATE pull_requests SET reviewer_id=?,review_assigned_at=? WHERE id=?",
                       (dev["developer_id"], now_iso(), alert["pull_request_id"]))
        actions.append(f"Reassigned task review to {dev['username']} ({dev['compatibility']}% skill match)")
    if can_split:
        keep, rest = SPLIT_MAP[task["story_points"]]
        db.execute("UPDATE tasks SET story_points = ? WHERE id = ?", (keep, task["id"]))
        new_task_id = db.execute(
            "INSERT INTO tasks (sprint_id,title,description,role,status,story_points,acceptance_criteria,required_skills,assignment_type) "
            "VALUES (?,?,?,?,?,?,?,?, 'unassigned')",
            (task["sprint_id"], f"{task['title']} (part 2)", task["description"], task["role"], "todo", rest,
             task["acceptance_criteria"], task["required_skills"]),
        ).lastrowid
        for req in db.execute("SELECT skill,weight FROM task_requirements WHERE task_id=?", (task["id"],)).fetchall():
            db.execute("INSERT INTO task_requirements(task_id,skill,weight) VALUES(?,?,?)",
                       (new_task_id, req["skill"], req["weight"]))
        if not dev and alert["pull_request_id"]:
            db.execute("UPDATE pull_requests SET review_assigned_at=? WHERE id=?",
                       (now_iso(), alert["pull_request_id"]))
            actions.append("Refreshed PR review window after splitting ticket")
        actions.append(f"Split ticket: {task['story_points']} points -> {keep} + {rest}")
    risk_result = await run_risk_agent(db, alert["project_id"], alert["sprint_id"])
    risk_after = risk_result["risk_score"]
    status = "resolved" if risk_after <= 70 else "open"
    db.execute(
        "UPDATE risk_alerts SET risk_score = ?, status = 'resolved', remediation_action = ? WHERE id = ?",
        (risk_after, "; ".join(actions), alert_id),
    )
    if status == "open":
        db.execute("UPDATE risk_alerts SET status='open' WHERE id=?", (alert_id,))
    db.execute(
        "INSERT INTO remediation_activities(risk_alert_id,task_id,actor_user_id,action_type,details,created_at) VALUES(?,?,?,?,?,?)",
        (alert_id, task["id"], user["id"], "auto_remediation", "; ".join(actions), now_iso()),
    )
    return {
        "alert_id": alert_id, "task_id": task["id"], "new_task_id": new_task_id,
        "risk_before": risk_before, "risk_after": risk_after, "high_risk": risk_after > 70,
        "status": status, "actions": actions,
    }


@app.get("/api/projects/{project_id}/agents")
def list_agent_runs(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    rows = db.execute(
        "SELECT l.* FROM agent_execution_logs l JOIN (SELECT agent_name,MAX(id) id FROM agent_execution_logs "
        "WHERE project_id=? GROUP BY agent_name) latest ON latest.id=l.id ORDER BY l.id",
        (project_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# ----------------------------------------------------------------------------
# FR9: persisted release notes
# ----------------------------------------------------------------------------
def make_release_notes(project_name: str, sprint: dict, tasks: list[dict]) -> str:
    title = sprint["name"] if sprint else "Completed sprint work"
    lines = [f"# {project_name} - {title} Release Notes", "", f"Generated: {now_iso()}", "",
             "## Delivered", ""]
    if not tasks:
        lines.append("No completed tasks were found for this sprint.")
    for task in tasks:
        lines.append(f"### {task['title']}")
        lines.append(f"- Area: {task['role']} | Story points: {task['story_points']}")
        if task["description"]:
            lines.append(f"- Summary: {task['description']}")
        if task["acceptance_criteria"]:
            lines.append(f"- Accepted: {task['acceptance_criteria']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


@app.post("/api/projects/{project_id}/release-notes", status_code=201)
def generate_release_notes(project_id: int, body: ReleaseNotesIn,
                           user: dict = Depends(require_roles(*MANAGERS)), db=Depends(get_db)):
    project = _project_for_user(db, project_id, user)
    sprint = None
    if body.sprint_id:
        sprint = db.execute("SELECT * FROM sprints WHERE id=? AND project_id=?", (body.sprint_id, project_id)).fetchone()
        if not sprint:
            raise HTTPException(404, "Sprint not found in this project.")
    else:
        sprint = db.execute("SELECT * FROM sprints WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    if not sprint:
        raise HTTPException(400, "There is no sprint to summarize.")
    tasks = [dict(row) for row in db.execute(
        "SELECT title,description,role,story_points,acceptance_criteria FROM tasks WHERE sprint_id=? AND status='done' ORDER BY id",
        (sprint["id"],),
    ).fetchall()]
    if not tasks:
        raise HTTPException(409, "Mark at least one task Done before generating release notes.")
    content = make_release_notes(project["name"], sprint, tasks)
    note_id = db.execute(
        "INSERT INTO release_notes(project_id,sprint_id,content,created_by,created_at) VALUES(?,?,?,?,?)",
        (project_id, sprint["id"], content, user["id"], now_iso()),
    ).lastrowid
    return {"id": note_id, "sprint_id": sprint["id"], "content": content, "task_count": len(tasks)}


@app.get("/api/projects/{project_id}/release-notes")
def latest_release_notes(project_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    _project_for_user(db, project_id, user)
    row = db.execute("SELECT * FROM release_notes WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    return dict(row) if row else None


@app.get("/api/release-notes/{note_id}/download")
def download_release_notes(note_id: int, user: dict = Depends(current_user), db=Depends(get_db)):
    row = db.execute("SELECT content,project_id FROM release_notes WHERE id=?", (note_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Release notes not found.")
    _project_for_user(db, row["project_id"], user)
    return PlainTextResponse(row["content"], media_type="text/markdown",
                             headers={"Content-Disposition": f'attachment; filename="release_notes_{note_id}.md"'})


# ----------------------------------------------------------------------------
# Database proof for the live demo
# ----------------------------------------------------------------------------
@app.get("/api/db/summary")
def db_summary(user: dict = Depends(current_user), db=Depends(get_db)):
    return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}


@app.get("/api/health")
async def health():
    agents = [
        ("Agent 1 — Spec-to-Architecture", ((f"Spec-to-Architecture ({ARCH_MODEL[0]})", ARCH_MODEL),)),
        ("Agent 2 — Task Breakdown and Sizing", ((f"Task Breakdown ({TASK_MODEL[0]})", TASK_MODEL),)),
        ("Agent 3 — Skill-Graph Task Matching", ((f"Embeddings ({EMBED_MODEL[0]})", EMBED_MODEL), (f"Match Rationale ({MATCH_MODEL[0]})", MATCH_MODEL))),
        ("Agent 4 — Predictive Risk Radar", ((f"Risk Radar ({RISK_MODEL[0]})", RISK_MODEL),)),
    ]

    async def probe_model(label: str, config: tuple[str, int]) -> dict:
        model, port = config
        try:
            async with httpx.AsyncClient(timeout=0.7, trust_env=False) as client:
                response = await client.get(f"http://127.0.0.1:{port}/api/tags")
                response.raise_for_status()
                names = [str(item.get("name", "")) for item in response.json().get("models", [])]
                installed = any(model.lower() in candidate.lower() or candidate.lower() in model.lower()
                                for candidate in names)
                return {"component": label, "model": model, "port": port, "reachable": True,
                        "model_installed": installed, "installed_models": names}
        except Exception:
            return {"component": label, "model": model, "port": port, "reachable": False,
                    "model_installed": False, "installed_models": []}

    async def probe_agent(name: str, components: tuple[tuple[str, tuple[str, int]], ...]) -> dict:
        models = await asyncio.gather(*(probe_model(label, config) for label, config in components))
        return {"name": name, "reachable": all(item["reachable"] for item in models),
                "model_installed": all(item["model_installed"] for item in models), "models": models}

    statuses = await asyncio.gather(*(probe_agent(name, components) for name, components in agents))
    single_model_mode = (ARCH_MODEL[0] == TASK_MODEL[0] == MATCH_MODEL[0] == RISK_MODEL[0] and
                         ARCH_MODEL[1] == TASK_MODEL[1] == MATCH_MODEL[1] == RISK_MODEL[1])
    return {
        "status": "ok",
        "single_model_mode": single_model_mode,
        "default_model": DEFAULT_MODEL,
        "default_port": DEFAULT_PORT,
        "agents": statuses,
        "models_are_never_downloaded_automatically": True,
    }

app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True, check_dir=False), name="frontend")


if __name__ == "__main__":
    # Easiest way to start:  python server.py   (then open http://127.0.0.1:8000)
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
