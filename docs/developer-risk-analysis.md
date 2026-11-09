# Developer Matching and Risk Analysis

This contribution extends the existing SprintOps AI developer and risk workflow.

## GitHub skill evidence

Developers can save a public GitHub username in My Skills and select Import GitHub skills. The backend reads public repositories only and extracts repository primary languages plus a conservative allowlist of technology topics. Private, forked and archived repositories are excluded.

Imported skills are stored with source `github` and repository-name evidence. This is an evidence signal, not a verified proficiency score; private repositories are not accessed.

The API endpoint is `POST /api/developers/me/github-sync` with a JSON body containing `github_username`. GitHub API rate limits and unavailable network access are reported without blocking manual skill profiles.

## Top-two developer recommendations

Task matching ranks available developers using required skills, saved proficiency, and current workload. The task-matches endpoint returns the two highest-ranked candidates so the project manager gets a focused recommendation list.

## Risk Radar

The existing rule-based risk calculation remains explainable and uses recorded sprint workload and open pull-request review delay. An unreviewed pull request waiting more than 48 hours is marked stalled. A score above 70 triggers a high-risk alert.

## Automatic release notes

When the final unfinished task in a sprint is moved to Done, SprintOps AI generates or refreshes one Markdown release-note record for that sprint. The task update response includes the generated note so the UI can show it immediately. Managers can still use the manual release-note action for an interim preview.

## Tests

Run the developer/risk regression tests with:

```bash
python -m unittest discover -s tests -p test_developer_risk.py
```
