"""데몬 하트비트: `state/daemon_heartbeat.json` 하나로 데몬 생존·잡별 마지막 실행·다음 예정을 밖에서
읽게 한다. 쓰는 쪽은 데몬뿐, 읽는 쪽은 `read_status`(웹·텔레그램).
생존 판정은 `daemon.lock` 의 pid + `same_process`.

파일: {pid, started_at, updated_at, stopped_at?, jobs: {id: {kind, market, last_start, last_end,
last_status, last_error, last_beat?, next_run}}}.
쓰기 실패는 경고만(하트비트가 잡을 죽이지 않는다)."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from trader.kernel.platform.procs import pid_alive, same_process

logger = logging.getLogger("trader.daemon")

FILE_NAME = "daemon_heartbeat.json"
LOCK_NAME = "daemon.lock"
STALE_S = 600  # 10분 동안 아무 박동도 없으면 멈춘 것으로 본다


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _blank_job(kind: str | None = None, market: str | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "market": market,
        "last_start": None,
        "last_end": None,
        "last_status": None,
        "last_error": None,
        "next_run": None,
    }


class Heartbeat:
    def __init__(self, state_dir: Path, now: Callable[[], datetime]) -> None:
        self.path = state_dir / FILE_NAME
        self._now = now
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {
            "pid": None,
            "started_at": None,
            "updated_at": None,
            "jobs": {},
        }

    def _previous_jobs(self) -> dict[str, Any]:
        """직전 프로세스가 남긴 잡별 상태 — 재시작해도 마지막 실행·오류 기록을 잃지 않게."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        jobs = data.get("jobs") if isinstance(data, dict) else None
        return jobs if isinstance(jobs, dict) else {}

    def start(self, *, pid: int, jobs: list[Any]) -> None:
        prev = self._previous_jobs()
        keep = ("last_start", "last_end", "last_status", "last_error")
        at = self._now()
        with self._lock:
            self._data = {
                "pid": pid,
                "started_at": _iso(at),
                "updated_at": _iso(at),
                "jobs": {
                    j.id: {
                        **_blank_job(j.kind, j.market),
                        **{
                            k: prev[j.id].get(k)
                            for k in keep
                            if isinstance(prev.get(j.id), dict)
                            # 죽기 직전 '실행 중' 은 끝나지 않은 실행이라 이어받지 않는다
                            and not (k == "last_status" and prev[j.id].get(k) == "running")
                        },
                    }
                    for j in jobs
                },
            }
            self._write()

    def _job(self, job_id: str) -> dict[str, Any]:
        return self._data["jobs"].setdefault(job_id, _blank_job())

    def job_started(self, job_id: str) -> None:
        with self._lock:
            j = self._job(job_id)
            j["last_start"] = _iso(self._now())
            j["last_status"] = "running"
            j["last_error"] = None
            self._touch()

    def job_finished(self, job_id: str, status: str, error: str | None = None) -> None:
        with self._lock:
            j = self._job(job_id)
            j["last_end"] = _iso(self._now())
            j["last_status"] = status
            j["last_error"] = error
            self._touch()

    def set_next(self, job_id: str, next_at: datetime | None) -> None:
        with self._lock:
            self._job(job_id)["next_run"] = _iso(next_at) if next_at is not None else None
            self._touch()

    def beat(self, job: str | None = None) -> None:
        """박동: updated_at 을 갱신한다. `job` 을 주면 그 잡의 last_beat 도 남긴다."""
        with self._lock:
            if job is not None:
                self._job(job)["last_beat"] = _iso(self._now())
            self._touch()

    def stop(self) -> None:
        with self._lock:
            self._data["stopped_at"] = _iso(self._now())
            self._touch()

    def _touch(self) -> None:
        self._data["updated_at"] = _iso(self._now())
        self._write()

    def _write(self) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            logger.warning("하트비트 기록 실패 %s: %s", self.path, e)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _secs(now: datetime, iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return max(0, int((now - datetime.fromisoformat(iso)).total_seconds()))
    except (ValueError, TypeError):
        return None


def read_status(state_dir: Path, now: datetime, schedule_jobs: list[Any] | None) -> dict:
    """잠금(pid 생존) + 하트비트 + 잡 정의를 합친다. 데몬이 없어도 잡 예정표는 나온다.
    `schedule_jobs` 는 ScheduledJob 목록. None 이면 하트비트가 가진 작업을 조회한다."""
    lock = _read_json(state_dir / LOCK_NAME) or {}
    hb = _read_json(state_dir / FILE_NAME) or {}
    try:
        lock_pid = int(lock.get("pid") or 0) or None
    except (ValueError, TypeError):
        lock_pid = None
    alive = bool(
        lock_pid and same_process(lock_pid, lock.get("proc_start") or None, alive=pid_alive)
    )
    hb_pid = hb.get("pid")
    age = _secs(now, hb.get("updated_at"))
    hb_jobs = hb.get("jobs") if isinstance(hb.get("jobs"), dict) else {}
    if schedule_jobs is None:
        jobs = [
            {"id": ident, "kind": rec.get("kind"), "market": rec.get("market"),
             "cron": None, "interval_s": None}
            for ident, rec in hb_jobs.items() if isinstance(rec, dict)
        ]
    else:
        jobs = [
            {"id": j.id, "kind": j.kind, "market": j.market, "cron": j.cron,
             "interval_s": j.interval_s} for j in schedule_jobs
        ]
    for j in jobs:
        rec = hb_jobs.get(j["id"])
        rec = rec if isinstance(rec, dict) else {}
        for key in ("last_start", "last_end", "last_status", "last_error", "next_run"):
            j[key] = rec.get(key)
    return {
        "alive": alive,
        "pid": lock_pid if alive else None,
        "started_at": lock.get("started_at") if alive else None,
        "uptime_s": _secs(now, lock.get("started_at")) if alive else None,
        "heartbeat_pid": hb_pid,
        "pid_mismatch": bool(alive and hb_pid is not None and hb_pid != lock_pid),
        "updated_at": hb.get("updated_at"),
        "age_s": age,
        "stale": bool(alive and age is not None and age > STALE_S),
        "stopped_at": hb.get("stopped_at"),
        "stale_after_s": STALE_S,
        "jobs": jobs,
    }
