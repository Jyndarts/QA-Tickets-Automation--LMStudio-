# ============================================================
# BUG REPORTER — Local Script
# ============================================================
# REQUIREMENTS:
#   pip install PyGithub gspread google-auth requests
#
# FILES NEEDED (place in same folder as this script):
#   service_account.json   ← downloaded from Google Cloud
#
# GOOGLE SHEET STRUCTURE:
#
#   Tab 1 — "Bug Tracker"  (auto-created, logs all issues)
#   Columns: Date | Project | Title | Priority | Label | GitHub URL
#
#   Tab 2 — "Task"  (you fill this in)
#   Columns:
#     A — Task        : raw task/bug description
#     B — Project No  : number matching the project list (1–10)
#     C — Status      : leave empty for new tasks
#                       script writes "Done" or "Error" after processing
#
#   Project number reference:
#     1  Project_name
#     2  Project_name
#     3  Project_name
#     4  Project_name
#
# ============================================================

import requests
import json
import os
import time
from datetime import datetime

from github import Github, GithubException
import gspread
from google.oauth2.service_account import Credentials

# ============================================================
# CONFIGURATION — fill these in
# ============================================================

GITHUB_TOKEN = "xxxxxxxxx"
SHEET_ID = "xxxxxxxxx"
SERVICE_ACCOUNT_FILE = "service_account.json"
LM_STUDIO_URL = "http://127.0.0.1:1234/v1/chat/completions"  # Change it according to the url provided by LMstudio

SHEET_TAB_TRACKER = "Bug Tracker"
SHEET_TAB_TASKS = "Task"

# Delay between tasks (seconds) — avoids hammering APIs
TASK_DELAY = 3


# ============================================================
# PROJECT → REPO MAP
# ============================================================

REPO_MAP = {
    1: ("project_name", "github_name/project_name"),
    2: ("project_name", "github_name/project_name"),  # You can enter more
}


# ============================================================
# GOOGLE SHEETS — Authorize
# ============================================================


def authorize_sheets():
    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        raise FileNotFoundError(
            f"'{SERVICE_ACCOUNT_FILE}' not found. "
            "Place it in the same folder as this script."
        )
    scopes = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=scopes)
    return gspread.authorize(creds)


def get_or_create_worksheet(sheet, tab_name: str, headers: list):
    try:
        worksheet = sheet.worksheet(tab_name)
    except gspread.exceptions.WorksheetNotFound:
        worksheet = sheet.add_worksheet(title=tab_name, rows="1000", cols="10")
        worksheet.append_row(headers)
        worksheet.format(
            f"A1:{chr(64 + len(headers))}1", {"textFormat": {"bold": True}}
        )
        print(f"  Created new tab: '{tab_name}'")
    return worksheet


# ============================================================
# TASK SHEET — Read pending tasks
# ============================================================

TASK_HEADERS = ["Task", "Project No", "Status"]
TRACKER_HEADERS = ["Date", "Project", "Title", "Priority", "Label", "GitHub URL"]

COL_TASK = 1
COL_PROJECT_NO = 2
COL_STATUS = 3


def get_pending_tasks(worksheet):
    all_rows = worksheet.get_all_values()

    if not all_rows:
        return []

    pending = []
    for i, row in enumerate(all_rows[1:], start=2):
        while len(row) < 3:
            row.append("")

        task = row[COL_TASK - 1].strip()
        project_no = row[COL_PROJECT_NO - 1].strip()
        status = row[COL_STATUS - 1].strip().lower()

        if not task or not project_no:
            continue
        if status in ("done", "error"):
            continue

        try:
            project_no = int(project_no)
        except ValueError:
            print(f"  ⚠️  Row {i}: invalid project number '{project_no}' — skipping.")
            continue

        if project_no not in REPO_MAP:
            print(f"  ⚠️  Row {i}: project number {project_no} not in map — skipping.")
            continue

        pending.append(
            {
                "row_index": i,
                "task": task,
                "project_no": project_no,
            }
        )

    return pending


def update_task_status(worksheet, row_index: int, status: str):
    worksheet.update_cell(row_index, COL_STATUS, status)


# ============================================================
# STEP 1 — LM Studio: Generate Bug Report
# ============================================================


def generate_bug_report(raw_task: str) -> dict:
    prompt = f"""You are a senior technical project manager at a software agency.
Convert the raw task or bug description below into a structured GitHub issue.

Return ONLY valid JSON. No markdown fences, no explanation, no preamble.

Raw Task:
{raw_task}

Return exactly this JSON structure:
{{
  "title": "Short descriptive issue title, max 10 words",
  "description": "Clear 2-3 sentence summary of what the issue is",
  "steps_to_reproduce": ["Step 1", "Step 2", "Step 3"],
  "expected_behavior": "What should happen when working correctly",
  "actual_behavior": "What is currently happening instead",
  "priority": "Critical|High|Medium|Low",
  "priority_reason": "One sentence explaining why this priority was chosen",
  "label": "bug|enhancement"
}}

Priority assignment rules:
- Critical : system down, login broken, data loss, payment failure, security issue
- High     : major feature broken, blocking multiple users, core flow affected
- Medium   : partial functionality affected, workaround exists
- Low      : minor UI glitch, typo, cosmetic problem

Label assignment rules:
- bug        : something is broken or not working as intended
- enhancement: new feature request or improvement to existing functionality
"""

    try:
        response = requests.post(
            LM_STUDIO_URL,
            json={
                "model": "local-model",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            },
            timeout=120,
        )
        response.raise_for_status()
    except requests.exceptions.ConnectionError:
        raise ConnectionError(
            "Cannot reach LM Studio. Make sure it is running and the server is started."
        )

    raw_text = response.json()["choices"][0]["message"]["content"].strip()
    raw_text = raw_text.replace("```json", "").replace("```", "").strip()

    start = raw_text.find("{")
    end = raw_text.rfind("}") + 1
    if start != -1 and end != 0:
        raw_text = raw_text[start:end]

    return json.loads(raw_text)


# ============================================================
# STEP 2 — GitHub: Create Issue
# ============================================================


def ensure_label(repo, name: str, color: str, description: str = ""):
    try:
        repo.get_label(name)
    except GithubException:
        repo.create_label(name=name, color=color, description=description)


def create_github_issue(repo_full_name: str, report: dict) -> str:
    g = Github(GITHUB_TOKEN)
    repo = g.get_repo(repo_full_name)

    ensure_label(repo, "bug", "d73a4a", "Something is not working")
    ensure_label(repo, "enhancement", "a2eeef", "New feature or improvement")

    priority_labels = {
        "priority: critical": ("b60205", "Immediate attention required"),
        "priority: high": ("e4e669", "Should be resolved soon"),
        "priority: medium": ("0075ca", "Normal priority"),
        "priority: low": ("cfd3d7", "Minor issue, low urgency"),
    }
    for label_name, (color, desc) in priority_labels.items():
        ensure_label(repo, label_name, color, desc)

    steps_text = "\n".join(
        f"{i + 1}. {step}" for i, step in enumerate(report["steps_to_reproduce"])
    )

    body = f"""## Title
{report['title']}
    
## Description
{report['description']}

## Steps to Reproduce
{steps_text}

## Expected Behavior
{report['expected_behavior']}

## Actual Behavior
{report['actual_behavior']}

## Priority
**{report['priority']}** — {report['priority_reason']}

"""

    issue = repo.create_issue(
        title=report["title"],
        body=body,
        labels=[report["label"], f"priority: {report['priority'].lower()}"],
    )

    return issue.html_url


# ============================================================
# STEP 3 — Google Sheets: Log to Bug Tracker
# ============================================================


def log_to_tracker(
    tracker_ws, project_name: str, title: str, issue_url: str, priority: str, label: str
):
    tracker_ws.append_row(
        [
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            project_name,
            title,
            priority,
            label,
            issue_url,
        ]
    )


# ============================================================
# BATCH RUNNER
# ============================================================


def run_batch():
    print()
    print("=" * 55)
    print("  BUG REPORTER — BATCH MODE")
    print("=" * 55)

    # ── Authorize ──
    print("\n⏳ Connecting to Google Sheets...")
    try:
        gc = authorize_sheets()
        sheet = gc.open_by_key(SHEET_ID)
    except Exception as e:
        print(f"❌ Google Sheets auth failed: {e}")
        return

    task_ws = get_or_create_worksheet(sheet, SHEET_TAB_TASKS, TASK_HEADERS)
    tracker_ws = get_or_create_worksheet(sheet, SHEET_TAB_TRACKER, TRACKER_HEADERS)
    print("✅ Connected.\n")

    # ── Read pending tasks ──
    pending = get_pending_tasks(task_ws)

    if not pending:
        print("✅ No pending tasks found. All done!")
        return

    print(f"Found {len(pending)} pending task(s).\n")
    print("-" * 55)

    done_count = 0
    error_count = 0

    for idx, task_row in enumerate(pending, start=1):
        row_index = task_row["row_index"]
        raw_task = task_row["task"]
        project_no = task_row["project_no"]

        project_name, repo_name = REPO_MAP[project_no]

        print(f"\n[{idx}/{len(pending)}] Row {row_index} → {project_name}")
        print(f"  Task: {raw_task[:80]}{'...' if len(raw_task) > 80 else ''}")

        # ── Generate report ──
        print("  ⏳ Generating bug report...")
        try:
            report = generate_bug_report(raw_task)
        except ConnectionError as e:
            print(f"  ❌ {e}")
            print("  Stopping — LM Studio is not reachable.")
            break
        except (json.JSONDecodeError, Exception) as e:
            print(f"  ❌ Report generation failed: {e}")
            update_task_status(task_ws, row_index, "Error")
            error_count += 1
            continue

        print(f"  ✅ Title    : {report['title']}")
        print(f"     Priority : {report['priority']} | Label: {report['label']}")

        # ── Create GitHub issue ──
        print("  ⏳ Creating GitHub issue...")
        try:
            issue_url = create_github_issue(repo_name, report)
            print(f"  ✅ Issue    : {issue_url}")
        except Exception as e:
            print(f"  ❌ GitHub error: {e}")
            update_task_status(task_ws, row_index, "Error")
            error_count += 1
            continue

        # ── Log to Bug Tracker ──
        print("  ⏳ Logging to Bug Tracker tab...")
        try:
            log_to_tracker(
                tracker_ws,
                project_name,
                report["title"],
                issue_url,
                report["priority"],
                report["label"],
            )
            print("  ✅ Logged.")
        except Exception as e:
            print(f"  ❌ Sheet logging error: {e}")

        # ── Mark Done ──
        update_task_status(task_ws, row_index, "Done")
        done_count += 1
        print(f"  ✅ Status   : Done")
        print("-" * 55)

        if idx < len(pending):
            time.sleep(TASK_DELAY)

    # ── Summary ──
    print()
    print("=" * 55)
    print("  BATCH COMPLETE")
    print("=" * 55)
    print(f"  Total processed : {done_count + error_count}")
    print(f"  Done            : {done_count}")
    print(f"  Errors          : {error_count}")
    if error_count > 0:
        print(f"\n  Rows marked 'Error' were skipped.")
        print(f"  Fix the task text and change Status back to")
        print(f"  blank to retry them next run.")
    print("=" * 55)
    print()


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    run_batch()
