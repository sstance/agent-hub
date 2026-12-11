"""Script-First Morning Scheduler with per-day idempotency and Master morning digest."""

from __future__ import annotations

import datetime as _dt
import sqlite3
import subprocess
from dataclasses import dataclass
from typing import List, Optional

from config.loader import WorkspaceConfig
from core.types import ScheduleJob


@dataclass
class JobRunRecord:
    bot_id: str
    job_id: str
    biz_date: str
    status: str  # "succeeded" | "failed" | "skipped_already_done"
    summary: str


class MorningScheduler:
    """Runs deterministic scripts first; invokes isolated project bot only on failure."""

    def __init__(self, cfg: WorkspaceConfig) -> None:
        self.cfg = cfg
        self._init_db()

    def _init_db(self) -> None:
        self.cfg.state_db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.cfg.state_db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_runs (
                    bot_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    biz_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (bot_id, job_id, biz_date)
                )
                """
            )

    def has_succeeded_today(self, bot_id: str, job_id: str, biz_date: str) -> bool:
        with sqlite3.connect(self.cfg.state_db_path) as conn:
            row = conn.execute(
                "SELECT status FROM job_runs WHERE bot_id=? AND job_id=? AND biz_date=?",
                (bot_id, job_id, biz_date),
            ).fetchone()
            return bool(row and row[0] == "succeeded")

    def _record(self, rec: JobRunRecord) -> None:
        now = _dt.datetime.now().isoformat(timespec="seconds")
        with sqlite3.connect(self.cfg.state_db_path) as conn:
            conn.execute(
                """
                INSERT INTO job_runs (bot_id, job_id, biz_date, status, summary, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, job_id, biz_date) DO UPDATE SET
                    status=excluded.status,
                    summary=excluded.summary,
                    updated_at=excluded.updated_at
                """,
                (rec.bot_id, rec.job_id, rec.biz_date, rec.status, rec.summary, now),
            )

    def run_job(self, job: ScheduleJob, biz_date: Optional[str] = None, force: bool = False) -> JobRunRecord:
        date_str = biz_date or _dt.date.today().isoformat()
        if not force and self.has_succeeded_today(job.bot_id, job.id, date_str):
            return JobRunRecord(
                bot_id=job.bot_id,
                job_id=job.id,
                biz_date=date_str,
                status="skipped_already_done",
                summary="Idempotent skip: already succeeded for this business date.",
            )

        spec = self.cfg.bots[job.bot_id]
        proc = subprocess.run(
            job.cmd,
            shell=True,
            cwd=str(spec.project_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        ok = proc.returncode == 0
        summary = (proc.stdout.strip() or proc.stderr.strip() or f"exit={proc.returncode}")[:300]
        rec = JobRunRecord(
            bot_id=job.bot_id,
            job_id=job.id,
            biz_date=date_str,
            status="succeeded" if ok else "failed",
            summary=summary,
        )
        self._record(rec)
        return rec

    def run_all(
        self,
        biz_date: Optional[str] = None,
        force: bool = False,
        on_failure_diagnose: Optional[object] = None,
        dry_run: bool = False,
    ) -> List[JobRunRecord]:
        """Run all configured schedule jobs with per-day idempotency; diagnose failures via isolated bot if requested."""
        results: List[JobRunRecord] = []
        for job in self.cfg.schedules:
            if not getattr(job, "enabled", True):
                continue
            rec = self.run_job(job, biz_date=biz_date, force=force)
            if rec.status == "failed" and job.on_failure == "invoke_bot" and on_failure_diagnose is not None:
                diag = on_failure_diagnose.run_bot_task(
                    job.bot_id,
                    f"Scheduled job `{job.id}` failed on {rec.biz_date}. Error summary:\n{rec.summary}\nDiagnose root cause.",
                    ephemeral=True,
                    dry_run=dry_run,
                )
                diag_note = (diag.stdout or diag.stderr or "").strip()[:120]
                if diag_note:
                    rec.summary = f"{rec.summary} | Bot诊断: {diag_note}"
            results.append(rec)
        return results

    def format_morning_digest(self, records: List[JobRunRecord]) -> str:
        lines = [f"### 今日早间任务总览 ({_dt.date.today().isoformat()})", ""]
        if not records:
            lines.append("- （当前未配置启用的定时任务）")
            return "\n".join(lines)
        for r in records:
            icon = "✅" if r.status == "succeeded" else ("⏭️" if r.status == "skipped_already_done" else "❌")
            lines.append(f"- {icon} **{r.bot_id} / {r.job_id}**：{r.status} — {r.summary}")
        return "\n".join(lines)
