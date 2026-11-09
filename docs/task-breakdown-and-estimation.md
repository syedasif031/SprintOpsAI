# Task Breakdown and Fibonacci Estimation

## Purpose

The Task Sizing Agent converts an approved feature requirement and its reviewed architecture into a small, actionable sprint backlog. It keeps implementation work visible across Backend, Frontend, and QA/testing.

## Workflow

1. The project manager submits a feature requirement as text or a supported document.
2. The Architecture Agent drafts the architecture and API contract for review.
3. After the manager approves the architecture, the Task Sizing Agent uses both the requirement and approved architecture to create tasks.
4. Each task receives a role, description, Fibonacci estimate, and observable acceptance criteria.
5. The backlog is saved to SQLite and displayed in the Task Breakdown list and Kanban board.
6. If the local task model is unavailable or returns invalid output, deterministic task templates create a labeled fallback backlog.

## Task quality rules

- Create distinct, independently actionable tasks; avoid vague items such as "do the backend".
- Cover Backend, Frontend, and QA/testing work.
- Keep tasks traceable to the submitted requirement and approved API/data design.
- Include validation, permissions, failure states, and tests where relevant.
- Give every task acceptance criteria that can be checked by a person or an automated test.
- Do not assign developers during generation; matching is handled by the next workflow stage.

## Fibonacci estimation

Accepted story-point values are **1, 2, 3, 5, 8, and 13**. Points represent relative effort and uncertainty, not hours.

| Points | Typical interpretation |
|---:|---|
| 1 | Very small, clear change |
| 2 | Small change with limited integration |
| 3 | Straightforward feature or test work |
| 5 | Moderate work across a few components |
| 8 | Large task with meaningful integration or uncertainty |
| 13 | Very large or uncertain task; review whether it should be split before sprint commitment |

A 13-point task can be divided into 5 + 8 during risk remediation. Project managers should still review any 13-point item before committing the sprint scope.

## Validation and regression tests

The API rejects estimates outside the Fibonacci scale. Existing databases are migrated without losing tasks or task requirement records.

Run the focused regression suite:

```bash
python -m unittest discover -s tests -p "test_task_breakdown.py" -v
```

Run all project tests:

```bash
python -m unittest discover -s tests -v
```
