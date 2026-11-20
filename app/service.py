"""Application services: table replacement, weighting jobs, result access.

Concurrency model
-----------------
A single process is assumed (docker compose runs one uvicorn worker).
``self._lock`` serialises table replacement and job bookkeeping; the heavy
LP work happens on a worker thread using its own SQLite connection.

Every source table is an immutable versioned snapshot.  Replacement only
flips a pointer row after the new snapshot is fully written, so a failed
upload cannot disturb the live table.  Results are always tagged with the
exact version pair they were computed from: as soon as either table is
replaced, the old pair becomes stale and its weights/differences stop being
served (the API reports "待配权").
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from . import database, weighting
from .errors import (
    AnalysisNotFoundError,
    JobRunningError,
    MissingTableError,
    MissingTargetsError,
    NoResultError,
    NotReadyError,
    ValidationError,
)

STATUS_LABELS = {
    "missing": "待配权（缺少数据表）",
    "pending": "待配权",
    "running": "配权计算中",
    "balanced": "已配平",
    "unbalanced": "无法配平",
    "failed": "计算失败",
}

ANALYSIS_STATUS_LABELS = {
    "running": "分析计算中",
    "completed": "分析已完成",
    "failed": "分析失败",
}

MIN_SAMPLING_GROUPS = 2
MAX_SAMPLING_GROUPS = 8
# Group differences below this (in household units) count as balanced.
BALANCE_EPS = 1e-4
# Weights that differ by less than this are considered untouched.
WEIGHT_MATCH_EPS = 1e-5


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _content_hash(records: list[dict]) -> str:
    payload = json.dumps(records, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class WeightingService:
    def __init__(self, db_path: str | None = None):
        self._db_path = db_path or database.DEFAULT_DB_PATH
        self._lock = threading.RLock()
        with database.db_session(self._db_path) as conn:
            database.init_db(conn)
        # One background thread at a time; a new replacement supersedes it.
        self._worker: threading.Thread | None = None
        self._worker_token: uuid.UUID | None = None
        # Leave-one-group-out analyses run on their own worker thread; they
        # never touch the formal weighting results.
        self._analysis_worker: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Snapshot reads
    # ------------------------------------------------------------------
    def _current_version(self, conn: sqlite3.Connection, table: str) -> int | None:
        row = conn.execute(
            "SELECT version FROM current_versions WHERE table_name = ?",
            (table,),
        ).fetchone()
        return None if row is None else row["version"]

    def _load_respondents(self, conn: sqlite3.Connection, version: int) -> list[dict]:
        rows = conn.execute(
            "SELECT household_id, district, size_band, init_weight "
            "FROM respondent_records WHERE version = ? ORDER BY household_id",
            (version,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _load_targets(self, conn: sqlite3.Connection, version: int) -> list[dict]:
        rows = conn.execute(
            "SELECT dimension, group_name, target_count "
            "FROM target_records WHERE version = ? "
            "ORDER BY dimension, group_name",
            (version,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Validation (runs before anything is written)
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_respondents(records: list[dict]) -> None:
        if not isinstance(records, list) or not records:
            raise ValidationError("应答名单不能为空")
        seen: set[str] = set()
        for idx, rec in enumerate(records):
            try:
                hid = str(rec["household_id"]).strip()
                district = str(rec["district"]).strip()
                band = str(rec["size_band"]).strip()
                weight = float(rec["init_weight"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValidationError(
                    f"第 {idx + 1} 行字段不完整或类型错误: {exc}",
                    {"index": idx},
                )
            if not hid or not district or not band:
                raise ValidationError(f"第 {idx + 1} 行存在空字段", {"index": idx})
            if weight != weight or weight in (float("inf"), float("-inf")):
                raise ValidationError(f"第 {idx + 1} 行初始权重不是有限数",
                                      {"index": idx})
            if weight <= 0:
                raise ValidationError(
                    f"第 {idx + 1} 行初始权重必须为正数", {"index": idx}
                )
            if hid in seen:
                raise ValidationError(
                    f"户号重复: {hid}", {"household_id": hid}
                )
            seen.add(hid)

    @staticmethod
    def _validate_targets(records: list[dict]) -> None:
        if not isinstance(records, list) or not records:
            raise ValidationError("总体目标表不能为空")
        seen: set[tuple[str, str]] = set()
        for idx, rec in enumerate(records):
            try:
                dimension = str(rec["dimension"]).strip()
                group = str(rec["group_name"]).strip()
                target = float(rec["target_count"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValidationError(
                    f"第 {idx + 1} 行字段不完整或类型错误: {exc}",
                    {"index": idx},
                )
            if dimension not in ("district", "size_band"):
                raise ValidationError(
                    f"第 {idx + 1} 行 dimension 必须为 district 或 size_band",
                    {"index": idx, "value": dimension},
                )
            if not group:
                raise ValidationError(f"第 {idx + 1} 行 group_name 为空",
                                      {"index": idx})
            if target != target or target in (float("inf"), float("-inf")):
                raise ValidationError(f"第 {idx + 1} 行目标户数不是有限数",
                                      {"index": idx})
            if target < 0:
                raise ValidationError(
                    f"第 {idx + 1} 行目标户数必须非负", {"index": idx}
                )
            key = (dimension, group)
            if key in seen:
                raise ValidationError(
                    f"分组目标重复: {dimension}/{group}",
                    {"dimension": dimension, "group_name": group},
                )
            seen.add(key)

    # ------------------------------------------------------------------
    # Whole-table replacement
    # ------------------------------------------------------------------
    def replace_respondents(self, records: list[dict]) -> dict:
        self._validate_respondents(records)
        normalized = [
            {
                "household_id": r["household_id"].strip(),
                "district": r["district"].strip(),
                "size_band": r["size_band"].strip(),
                "init_weight": float(r["init_weight"]),
            }
            for r in records
        ]
        digest = _content_hash(normalized)
        with self._lock, database.db_session(self._db_path) as conn:
            previous = self._current_version(conn, "respondents")
            version = self._insert_respondent_snapshot(conn, normalized, digest)
            conn.execute(
                "INSERT INTO current_versions(table_name, version) "
                "VALUES ('respondents', ?) "
                "ON CONFLICT(table_name) DO UPDATE SET version = excluded.version",
                (version,),
            )
            conn.commit()
        return {
            "table": "respondents",
            "version": version,
            "row_count": len(normalized),
            "content_hash": digest,
            "replaced_version": previous,
            "replaced_at": _utc_now(),
            "message": "应答名单换交成功，旧版权重与差额已停供，请重新发起配权",
        }

    def replace_targets(self, records: list[dict]) -> dict:
        self._validate_targets(records)
        normalized = [
            {
                "dimension": r["dimension"].strip(),
                "group_name": r["group_name"].strip(),
                "target_count": float(r["target_count"]),
            }
            for r in records
        ]
        digest = _content_hash(normalized)
        with self._lock, database.db_session(self._db_path) as conn:
            previous = self._current_version(conn, "targets")
            version = self._insert_target_snapshot(conn, normalized, digest)
            conn.execute(
                "INSERT INTO current_versions(table_name, version) "
                "VALUES ('targets', ?) "
                "ON CONFLICT(table_name) DO UPDATE SET version = excluded.version",
                (version,),
            )
            conn.commit()
        return {
            "table": "targets",
            "version": version,
            "row_count": len(normalized),
            "content_hash": digest,
            "replaced_version": previous,
            "replaced_at": _utc_now(),
            "message": "总体目标表换交成功，旧版权重与差额已停供，请重新发起配权",
        }

    def _insert_respondent_snapshot(
        self, conn: sqlite3.Connection, records: list[dict], digest: str
    ) -> int:
        cur = conn.execute(
            "INSERT INTO respondent_versions(created_at, row_count, content_hash) "
            "VALUES (?, ?, ?)",
            (_utc_now(), len(records), digest),
        )
        version = cur.lastrowid
        conn.executemany(
            "INSERT INTO respondent_records"
            "(version, household_id, district, size_band, init_weight) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    version,
                    r["household_id"],
                    r["district"],
                    r["size_band"],
                    r["init_weight"],
                )
                for r in records
            ],
        )
        return version

    def _insert_target_snapshot(
        self, conn: sqlite3.Connection, records: list[dict], digest: str
    ) -> int:
        cur = conn.execute(
            "INSERT INTO target_versions(created_at, row_count, content_hash) "
            "VALUES (?, ?, ?)",
            (_utc_now(), len(records), digest),
        )
        version = cur.lastrowid
        conn.executemany(
            "INSERT INTO target_records"
            "(version, dimension, group_name, target_count) "
            "VALUES (?, ?, ?, ?)",
            [
                (version, r["dimension"], r["group_name"], r["target_count"])
                for r in records
            ],
        )
        return version

    # ------------------------------------------------------------------
    # Status + job lifecycle
    # ------------------------------------------------------------------
    def get_status(self) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            r_ver = self._current_version(conn, "respondents")
            t_ver = self._current_version(conn, "targets")
            missing = []
            if r_ver is None:
                missing.append("respondents")
            if t_ver is None:
                missing.append("targets")
            if missing:
                return {
                    "status": "missing",
                    "status_label": STATUS_LABELS["missing"],
                    "respondent_version": None,
                    "target_version": None,
                    "missing_tables": missing,
                    "message": "两表尚未齐备，无法配权",
                }

            job = self._latest_job(conn, r_ver, t_ver)
            if job is None:
                return {
                    "status": "pending",
                    "status_label": STATUS_LABELS["pending"],
                    "respondent_version": r_ver,
                    "target_version": t_ver,
                    "message": "当前两表版本尚无配权结果，请发起配权",
                }
            return self._status_from_job(job, r_ver, t_ver)

    def _status_from_job(
        self, job: sqlite3.Row, r_ver: int, t_ver: int
    ) -> dict:
        status = job["status"]
        body = {
            "status": status,
            "status_label": STATUS_LABELS[status],
            "respondent_version": r_ver,
            "target_version": t_ver,
            "job_id": job["id"],
        }
        if status == "running":
            body["message"] = "配权计算中，请稍后查询"
        elif status == "balanced":
            body["message"] = "已配平，可领取逐户权重"
            body["objective_gap"] = job["objective_gap"]
        elif status == "unbalanced":
            body["message"] = "无法配平，请领取各组差额排查缺样"
            body["objective_gap"] = job["objective_gap"]
        else:  # failed
            body["message"] = f"计算失败: {job['error_reason']}"
            body["error_reason"] = job["error_reason"]
        return body

    def _latest_job(
        self, conn: sqlite3.Connection, r_ver: int, t_ver: int
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM weighting_jobs "
            "WHERE respondent_version = ? AND target_version = ? "
            "ORDER BY id DESC LIMIT 1",
            (r_ver, t_ver),
        ).fetchone()

    def start_weighting(self) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            r_ver = self._current_version(conn, "respondents")
            t_ver = self._current_version(conn, "targets")
            if r_ver is None or t_ver is None:
                missing = [
                    name
                    for name, ver in (
                        ("respondents", r_ver),
                        ("targets", t_ver),
                    )
                    if ver is None
                ]
                raise MissingTableError(
                    "缺少必需数据表，无法发起配权",
                    {"missing_tables": missing},
                )

            job = self._latest_job(conn, r_ver, t_ver)
            if job is not None and job["status"] == "running":
                raise JobRunningError(
                    "当前两表版本正在配权计算中，请勿重复发起",
                    {"job_id": job["id"]},
                )

            # Coverage check: every group occurring in the roster must have
            # a target, otherwise weighted counts for that group cannot be
            # evaluated.
            missing_groups = self._missing_groups(conn, r_ver, t_ver)
            if missing_groups:
                raise MissingTargetsError(
                    "总体目标表缺少名单中出现的分组目标",
                    {"missing_group_targets": missing_groups},
                )

            cur = conn.execute(
                "INSERT INTO weighting_jobs"
                "(respondent_version, target_version, status, created_at) "
                "VALUES (?, ?, 'running', ?)",
                (r_ver, t_ver, _utc_now()),
            )
            job_id = cur.lastrowid
            conn.commit()

        token = uuid.uuid4()
        self._worker_token = token
        thread = threading.Thread(
            target=self._run_job,
            args=(job_id, r_ver, t_ver, token),
            name=f"weighting-job-{job_id}",
            daemon=True,
        )
        self._worker = thread
        thread.start()
        return {
            "job_id": job_id,
            "status": "running",
            "status_label": STATUS_LABELS["running"],
            "respondent_version": r_ver,
            "target_version": t_ver,
            "message": "配权作业已开始",
        }

    def _missing_groups(
        self,
        conn: sqlite3.Connection,
        r_ver: int,
        t_ver: int,
    ) -> list[dict]:
        targets = self._load_targets(conn, t_ver)
        covered = {(t["dimension"], t["group_name"]) for t in targets}
        missing: list[dict] = []
        for dimension, column in (("district", "district"),
                                  ("size_band", "size_band")):
            rows = conn.execute(
                f"SELECT DISTINCT {column} AS g FROM respondent_records "
                "WHERE version = ? ORDER BY g",
                (r_ver,),
            ).fetchall()
            for row in rows:
                if (dimension, row["g"]) not in covered:
                    missing.append(
                        {"dimension": dimension, "group_name": row["g"]}
                    )
        return missing

    def _run_job(self, job_id: int, r_ver: int, t_ver: int, token: uuid.UUID) -> None:
        try:
            with database.db_session(self._db_path) as conn:
                # Immutable snapshots: safe to read without holding the lock.
                households = self._load_respondents(conn, r_ver)
                target_rows = self._load_targets(conn, t_ver)
                target_tuples = [
                    (t["dimension"], t["group_name"], t["target_count"])
                    for t in target_rows
                ]
            result = weighting.solve(households, target_tuples)

            with self._lock:
                # Superseded by a table replacement while we were computing.
                if self._worker_token != token:
                    return
                with database.db_session(self._db_path) as conn:
                    if not self._pair_is_current(conn, r_ver, t_ver):
                        return
                    if result.failure_reason is not None:
                        conn.execute(
                            "UPDATE weighting_jobs SET status='failed', "
                            "error_reason=?, finished_at=? WHERE id=?",
                            (result.failure_reason, _utc_now(), job_id),
                        )
                    elif result.balanced:
                        conn.execute(
                            "UPDATE weighting_jobs SET status='balanced', "
                            "is_balanced=1, objective_gap=?, "
                            "error_reason=NULL, finished_at=? WHERE id=?",
                            (result.gap, _utc_now(), job_id),
                        )
                        conn.executemany(
                            "INSERT INTO weight_results"
                            "(job_id, household_id, weight) VALUES (?, ?, ?)",
                            [
                                (job_id, hh["household_id"], w)
                                for hh, w in zip(households, result.weights)
                            ],
                        )
                        conn.executemany(
                            "INSERT INTO diff_results"
                            "(job_id, dimension, group_name, weighted, "
                            "target_count, difference) VALUES (?, ?, ?, ?, ?, ?)",
                            [
                                (
                                    job_id,
                                    d["dimension"],
                                    d["group_name"],
                                    d["weighted_count"],
                                    d["target_count"],
                                    d["difference"],
                                )
                                for d in result.group_diffs
                            ],
                        )
                    else:
                        conn.execute(
                            "UPDATE weighting_jobs SET status='unbalanced', "
                            "is_balanced=0, objective_gap=?, "
                            "error_reason=NULL, finished_at=? WHERE id=?",
                            (result.gap, _utc_now(), job_id),
                        )
                        conn.executemany(
                            "INSERT INTO diff_results"
                            "(job_id, dimension, group_name, weighted, "
                            "target_count, difference) VALUES (?, ?, ?, ?, ?, ?)",
                            [
                                (
                                    job_id,
                                    d["dimension"],
                                    d["group_name"],
                                    d["weighted_count"],
                                    d["target_count"],
                                    d["difference"],
                                )
                                for d in result.group_diffs
                            ],
                        )
                    conn.commit()
        except Exception as exc:  # pragma: no cover - defensive
            with self._lock:
                if self._worker_token != token:
                    return
                with database.db_session(self._db_path) as conn:
                    if not self._pair_is_current(conn, r_ver, t_ver):
                        return
                    conn.execute(
                        "UPDATE weighting_jobs SET status='failed', "
                        "error_reason=?, finished_at=? WHERE id=?",
                        (f"配权计算异常: {exc!r}", _utc_now(), job_id),
                    )
                    conn.commit()

    def _pair_is_current(
        self, conn: sqlite3.Connection, r_ver: int, t_ver: int
    ) -> bool:
        return (
            self._current_version(conn, "respondents") == r_ver
            and self._current_version(conn, "targets") == t_ver
        )

    # ------------------------------------------------------------------
    # Result access (always carries both table versions)
    # ------------------------------------------------------------------
    def _current_finished_job(self, conn: sqlite3.Connection):
        r_ver = self._current_version(conn, "respondents")
        t_ver = self._current_version(conn, "targets")
        if r_ver is None or t_ver is None:
            missing = [
                name
                for name, ver in (
                    ("respondents", r_ver),
                    ("targets", t_ver),
                )
                if ver is None
            ]
            raise MissingTableError(
                "缺少必需数据表", {"missing_tables": missing}
            )
        job = self._latest_job(conn, r_ver, t_ver)
        if job is None:
            raise NotReadyError(
                "当前两表版本尚未完成配权，结果待生成",
                {
                    "respondent_version": r_ver,
                    "target_version": t_ver,
                },
            )
        if job["status"] == "running":
            raise NotReadyError(
                "配权计算中，请稍后再查询",
                {"job_id": job["id"]},
            )
        if job["status"] == "failed":
            raise NoResultError(
                f"配权计算失败: {job['error_reason']}",
                {
                    "job_id": job["id"],
                    "error_reason": job["error_reason"],
                    "respondent_version": r_ver,
                    "target_version": t_ver,
                },
            )
        return job, r_ver, t_ver

    def get_weights(self, limit: int | None = None, offset: int = 0) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            job, r_ver, t_ver = self._current_finished_job(conn)
            if job["status"] != "balanced":
                raise NoResultError(
                    "当前两表版本无法配平，逐户权重不可领取；"
                    "请调用差额接口查看各组加权户数与目标的差额",
                    {
                        "job_id": job["id"],
                        "objective_gap": job["objective_gap"],
                        "respondent_version": r_ver,
                        "target_version": t_ver,
                    },
                )
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM weight_results WHERE job_id = ?",
                (job["id"],),
            ).fetchone()["c"]
            sql = (
                "SELECT household_id, weight FROM weight_results "
                "WHERE job_id = ? ORDER BY household_id"
            )
            params: list = [job["id"]]
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                params.extend([int(limit), int(offset)])
            rows = conn.execute(sql, params).fetchall()
            return {
                "status": "balanced",
                "job_id": job["id"],
                "respondent_version": r_ver,
                "target_version": t_ver,
                "objective_gap": job["objective_gap"],
                "total_count": total,
                "limit": limit,
                "offset": offset,
                "weights": [dict(r) for r in rows],
            }

    def get_differences(self) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            job, r_ver, t_ver = self._current_finished_job(conn)
            rows = conn.execute(
                "SELECT dimension, group_name, weighted AS weighted_count, "
                "target_count, difference FROM diff_results "
                "WHERE job_id = ? ORDER BY dimension, group_name",
                (job["id"],),
            ).fetchall()
            return {
                "status": job["status"],
                "job_id": job["id"],
                "respondent_version": r_ver,
                "target_version": t_ver,
                "objective_gap": job["objective_gap"],
                "is_balanced": bool(job["is_balanced"]),
                "differences": [dict(r) for r in rows],
                "message": (
                    "各组加权户数减目标户数的差额（difference = weighted - target）"
                    if job["status"] == "unbalanced"
                    else "当前版本已配平，差额仅作核验参考"
                ),
            }

    def get_versions(self) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            r_ver = self._current_version(conn, "respondents")
            t_ver = self._current_version(conn, "targets")
            r_meta = None
            t_meta = None
            if r_ver is not None:
                r_meta = dict(conn.execute(
                    "SELECT version, created_at, row_count, content_hash "
                    "FROM respondent_versions WHERE version = ?",
                    (r_ver,),
                ).fetchone())
            if t_ver is not None:
                t_meta = dict(conn.execute(
                    "SELECT version, created_at, row_count, content_hash "
                    "FROM target_versions WHERE version = ?",
                    (t_ver,),
                ).fetchone())
            return {
                "respondents": r_meta,
                "targets": t_meta,
            }

    # ------------------------------------------------------------------
    # Leave-one-sampling-group-out analysis
    # ------------------------------------------------------------------
    def start_analysis(self, job_id: int, records: list[dict]) -> dict:
        """Validate a trip table and attach it to the supplied formal job.

        The job must be the one currently serving results (current version
        pair, already balanced); its weights are the "formal weights" used as
        the reference for every drop-one re-weight.  The trip snapshot is
        copied immediately, so the analysis keeps working on this snapshot
        even if either source table is replaced while it runs.
        """
        self._validate_trips(records)
        with self._lock, database.db_session(self._db_path) as conn:
            r_ver = self._current_version(conn, "respondents")
            t_ver = self._current_version(conn, "targets")
            if r_ver is None or t_ver is None:
                missing = [
                    name
                    for name, ver in (
                        ("respondents", r_ver),
                        ("targets", t_ver),
                    )
                    if ver is None
                ]
                raise MissingTableError(
                    "缺少必需数据表，无法发起删组分析",
                    {"missing_tables": missing},
                )
            job = self._latest_job(conn, r_ver, t_ver)
            if job is None:
                raise NotReadyError(
                    "当前两表版本尚未发起正式配权，删组分析须以正式配权结果为基准",
                    {
                        "respondent_version": r_ver,
                        "target_version": t_ver,
                    },
                )
            if job["status"] == "running":
                raise NotReadyError(
                    "当前两表版本正式配权仍在计算中，请稍后再发起删组分析",
                    {
                        "job_id": job["id"],
                        "respondent_version": r_ver,
                        "target_version": t_ver,
                    },
                )
            if job["status"] != "balanced":
                raise NoResultError(
                    "当前两表版本正式配权未能配平，"
                    "无法以正式权重为基准计算出行分担率",
                    {
                        "job_id": job["id"],
                        "objective_gap": job["objective_gap"],
                        "respondent_version": r_ver,
                        "target_version": t_ver,
                    },
                )
            if job["id"] != job_id:
                raise ValidationError(
                    f"作业 {job_id} 不是当前供数的已配平作业，"
                    f"当前作业号为 {job['id']}",
                    {
                        "job_id": job_id,
                        "current_job_id": job["id"],
                        "respondent_version": r_ver,
                        "target_version": t_ver,
                    },
                )

            roster = self._load_respondents(conn, r_ver)
            formal = self._load_formal_weights(conn, job["id"])
            self._check_trip_coverage(records, roster, formal)

            groups = {rec["sampling_group"] for rec in records}
            if not MIN_SAMPLING_GROUPS <= len(groups) <= MAX_SAMPLING_GROUPS:
                raise ValidationError(
                    f"抽样组数量须为 {MIN_SAMPLING_GROUPS}～"
                    f"{MAX_SAMPLING_GROUPS} 个，实际为 {len(groups)} 个",
                    {"sampling_group_count": len(groups)},
                )

            normalized = sorted(
                (
                    {
                        "household_id": rec["household_id"],
                        "sampling_group": rec["sampling_group"],
                        "total_trips": rec["total_trips"],
                        "transit_trips": rec["transit_trips"],
                    }
                    for rec in records
                ),
                key=lambda rec: rec["household_id"],
            )

            cur = conn.execute(
                "INSERT INTO analysis_jobs"
                "(source_job_id, respondent_version, target_version, "
                " sampling_group_count, status, created_at) "
                "VALUES (?, ?, ?, ?, 'running', ?)",
                (job["id"], r_ver, t_ver, len(groups), _utc_now()),
            )
            analysis_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO analysis_trips"
                "(analysis_id, household_id, sampling_group, total_trips, "
                " transit_trips) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        analysis_id,
                        rec["household_id"],
                        rec["sampling_group"],
                        rec["total_trips"],
                        rec["transit_trips"],
                    )
                    for rec in normalized
                ],
            )
            conn.commit()

        thread = threading.Thread(
            target=self._run_analysis,
            args=(analysis_id,),
            name=f"analysis-job-{analysis_id}",
            daemon=True,
        )
        self._analysis_worker = thread
        thread.start()
        return {
            "analysis_id": analysis_id,
            "status": "running",
            "status_label": ANALYSIS_STATUS_LABELS["running"],
            "job_id": job["id"],
            "respondent_version": r_ver,
            "target_version": t_ver,
            "sampling_group_count": len(groups),
            "message": "删组分析已受理，正在计算",
        }

    @staticmethod
    def _validate_trips(records: list[dict]) -> None:
        if not isinstance(records, list) or not records:
            raise ValidationError("逐户出行记录不能为空")
        seen: set[str] = set()
        for idx, rec in enumerate(records):
            try:
                hid = str(rec["household_id"]).strip()
                group = str(rec["sampling_group"]).strip()
                total = rec["total_trips"]
                transit = rec["transit_trips"]
            except (KeyError, TypeError) as exc:
                raise ValidationError(
                    f"第 {idx + 1} 行字段不完整: {exc}", {"index": idx}
                )
            if not hid or not group:
                raise ValidationError(f"第 {idx + 1} 行存在空字段",
                                      {"index": idx})
            for name, value in (("total_trips", total),
                                ("transit_trips", transit)):
                if isinstance(value, bool) or not isinstance(value, int):
                    if not (
                        isinstance(value, float)
                        and value.is_integer()
                    ):
                        raise ValidationError(
                            f"第 {idx + 1} 行 {name} 必须为非负整数",
                            {"index": idx, "field": name},
                        )
                if int(value) < 0:
                    raise ValidationError(
                        f"第 {idx + 1} 行 {name} 必须为非负整数",
                        {"index": idx, "field": name},
                    )
            if int(transit) > int(total):
                raise ValidationError(
                    f"第 {idx + 1} 行公交次数不得超过总出行次数",
                    {"index": idx, "household_id": hid},
                )
            if hid in seen:
                raise ValidationError(
                    f"户号重复: {hid}", {"household_id": hid}
                )
            seen.add(hid)

    @staticmethod
    def _check_trip_coverage(
        records: list[dict],
        roster: list[dict],
        formal: dict[str, float],
    ) -> None:
        roster_ids = {hh["household_id"] for hh in roster}
        provided_set = {rec["household_id"] for rec in records}
        missing = sorted(roster_ids - provided_set)
        unknown = sorted(provided_set - roster_ids)
        if missing or unknown:
            raise ValidationError(
                "逐户出行记录必须当版名单每户一行，且不得出现名单之外的户号",
                {
                    "missing_households": missing[:50],
                    "missing_count": len(missing),
                    "unknown_households": unknown[:50],
                    "unknown_count": len(unknown),
                },
            )
        if set(formal) != roster_ids:
            raise ValidationError("正式配权结果的户号与当前应答名单不一致")

    def _load_formal_weights(
        self, conn: sqlite3.Connection, job_id: int
    ) -> dict[str, float]:
        rows = conn.execute(
            "SELECT household_id, weight FROM weight_results WHERE job_id = ?",
            (job_id,),
        ).fetchall()
        return {r["household_id"]: float(r["weight"]) for r in rows}

    def _run_analysis(self, analysis_id: int) -> None:
        try:
            with database.db_session(self._db_path) as conn:
                analysis = conn.execute(
                    "SELECT * FROM analysis_jobs WHERE id = ?",
                    (analysis_id,),
                ).fetchone()
                if analysis is None:
                    return
                households = self._load_respondents(
                    conn, analysis["respondent_version"]
                )
                target_rows = self._load_targets(
                    conn, analysis["target_version"]
                )
                formal = self._load_formal_weights(
                    conn, analysis["source_job_id"]
                )
                trips = {
                    r["household_id"]: dict(r)
                    for r in conn.execute(
                        "SELECT household_id, sampling_group, total_trips, "
                        "transit_trips FROM analysis_trips "
                        "WHERE analysis_id = ?",
                        (analysis_id,),
                    ).fetchall()
                }

            report = self._compute_analysis(households, target_rows,
                                            formal, trips)

            with self._lock, database.db_session(self._db_path) as conn:
                # The analysis may only be published once, and only while it
                # is still the running acceptance.  On any failure nothing is
                # written: the report is all-or-nothing.
                updated = conn.execute(
                    "UPDATE analysis_jobs SET status='completed', "
                    "full_weighted_total_trips=?, "
                    "full_weighted_transit_trips=?, full_transit_share=?, "
                    "full_share_estimable=?, error_reason=NULL, "
                    "finished_at=? WHERE id=? AND status='running'",
                    (
                        report["full_sample"]["weighted_total_trips"],
                        report["full_sample"]["weighted_transit_trips"],
                        report["full_sample"]["transit_share"],
                        1 if report["full_sample"]["estimable"] else 0,
                        _utc_now(),
                        analysis_id,
                    ),
                ).rowcount
                if updated != 1:
                    conn.rollback()
                    return
                conn.executemany(
                    "INSERT INTO analysis_cases"
                    "(analysis_id, excluded_group, outcome, "
                    " remaining_households, is_balanced, "
                    " objective_difference_sum, "
                    " weighted_total_trips, weighted_transit_trips, "
                    " transit_share, change_pp, differences_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            analysis_id,
                            case["excluded_group"],
                            case["outcome"],
                            case["remaining_households"],
                            1 if case["balanced"] else 0,
                            case["objective_difference_sum"],
                            case["weighted_total_trips"],
                            case["weighted_transit_trips"],
                            case["transit_share"],
                            case["change_pp"],
                            json.dumps(case["differences"], ensure_ascii=False),
                        )
                        for case in report["cases"]
                    ],
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001 - surfaced as failure_reason
            with self._lock, database.db_session(self._db_path) as conn:
                conn.execute(
                    "UPDATE analysis_jobs SET status='failed', "
                    "error_reason=?, finished_at=? "
                    "WHERE id=? AND status='running'",
                    (f"删组分析计算异常: {exc}", _utc_now(), analysis_id),
                )
                conn.commit()

    def _compute_analysis(
        self,
        households: list[dict],
        target_rows: list[dict],
        formal: dict[str, float],
        trips: dict[str, dict],
    ) -> dict:
        targets = [
            (t["dimension"], t["group_name"], float(t["target_count"]))
            for t in target_rows
        ]

        # Full-sample share uses the formal weights untouched.
        full_total = 0.0
        full_transit = 0.0
        for hh in households:
            hid = hh["household_id"]
            weight = formal[hid]
            trip = trips[hid]
            full_total += weight * trip["total_trips"]
            full_transit += weight * trip["transit_trips"]
        full_share = None if full_total <= WEIGHT_MATCH_EPS else \
            full_transit / full_total

        groups = sorted({trip["sampling_group"] for trip in trips.values()})
        cases: list[dict] = []
        for excluded in groups:
            kept = [
                hh for hh in households
                if trips[hh["household_id"]]["sampling_group"] != excluded
            ]
            total_kept = 0.0
            transit_kept = 0.0
            for hh in kept:
                hid = hh["household_id"]
                trip = trips[hid]
                total_kept += formal[hid] * trip["total_trips"]
                transit_kept += formal[hid] * trip["transit_trips"]

            if not kept:
                # Every target group is empty; its difference is -target and
                # still counts towards the absolute-difference objective.
                diffs = [
                    {
                        "dimension": dimension,
                        "group_name": name,
                        "target_count": target,
                        "weighted_count": 0.0,
                        "difference": -target,
                    }
                    for dimension, name, target in targets
                ]
                cases.append(
                    self._case(
                        excluded, kept, None, diffs, total_kept,
                        transit_kept, full_share,
                    )
                )
                continue

            reference = [formal[hh["household_id"]] for hh in kept]
            result = weighting.solve_reweighted(kept, targets, reference)
            if result.failure_reason is not None:
                raise RuntimeError(
                    f"剔除抽样组 {excluded} 时求解失败: "
                    f"{result.failure_reason}"
                )

            diffs = sorted(
                (
                    {
                        "dimension": d["dimension"],
                        "group_name": d["group_name"],
                        "target_count": d["target_count"],
                        "weighted_count": d["weighted_count"],
                        "difference": d["difference"],
                    }
                    for d in result.group_diffs
                ),
                key=lambda d: (d["dimension"], d["group_name"]),
            )
            total_r = 0.0
            transit_r = 0.0
            for hh, weight in zip(kept, result.weights):
                trip = trips[hh["household_id"]]
                total_r += weight * trip["total_trips"]
                transit_r += weight * trip["transit_trips"]
            cases.append(
                self._case(
                    excluded, kept, result, diffs, total_r, transit_r,
                    full_share,
                )
            )

        return {
            "full_sample": {
                "weighted_total_trips": full_total,
                "weighted_transit_trips": full_transit,
                "transit_share": full_share,
                "estimable": full_share is not None,
            },
            "cases": cases,
        }

    @staticmethod
    def _case(
        excluded: str,
        kept: list[dict],
        result,
        diffs: list[dict],
        total: float,
        transit: float,
        full_share: float | None,
    ) -> dict:
        balanced = bool(result is not None and result.balanced)
        estimable = total > WEIGHT_MATCH_EPS
        share = (transit / total) if estimable else None
        if share is None or full_share is None:
            change = None
        else:
            change = (share - full_share) * 100.0
        return {
            "excluded_group": excluded,
            "remaining_households": len(kept),
            "balanced": balanced,
            "objective_difference_sum": sum(
                abs(d["difference"]) for d in diffs
            ),
            "differences": diffs if not balanced else [],
            "weighted_total_trips": total,
            "weighted_transit_trips": transit,
            "transit_share": share,
            "change_pp": change,
            "outcome": "estimable" if estimable else "not_estimable",
        }

    def get_analysis(self, analysis_id: int) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            analysis = conn.execute(
                "SELECT * FROM analysis_jobs WHERE id = ?",
                (analysis_id,),
            ).fetchone()
            if analysis is None:
                raise AnalysisNotFoundError(
                    f"删组分析不存在: {analysis_id}",
                    {"analysis_id": analysis_id},
                )
            if analysis["status"] == "running":
                return {
                    "analysis_id": analysis_id,
                    "status": "running",
                    "status_label": ANALYSIS_STATUS_LABELS["running"],
                    "job_id": analysis["source_job_id"],
                    "respondent_version": analysis["respondent_version"],
                    "target_version": analysis["target_version"],
                    "message": "删组分析计算中，请稍后查询",
                }
            if analysis["status"] == "failed":
                return {
                    "analysis_id": analysis_id,
                    "status": "failed",
                    "status_label": ANALYSIS_STATUS_LABELS["failed"],
                    "job_id": analysis["source_job_id"],
                    "respondent_version": analysis["respondent_version"],
                    "target_version": analysis["target_version"],
                    "error_reason": analysis["error_reason"],
                    "message": f"删组分析失败: {analysis['error_reason']}；"
                               "未生成部分报告",
                }
            return self._analysis_report(conn, analysis)

    def get_latest_analysis(self) -> dict:
        with self._lock, database.db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT id FROM analysis_jobs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise AnalysisNotFoundError("尚无删组分析", {})
            analysis_id = row["id"]
        return self.get_analysis(analysis_id)

    def _analysis_report(self, conn: sqlite3.Connection, analysis) -> dict:
        cases = []
        for row in conn.execute(
            "SELECT * FROM analysis_cases WHERE analysis_id = ? "
            "ORDER BY excluded_group",
            (analysis["id"],),
        ).fetchall():
            case = {
                "excluded_group": row["excluded_group"],
                "outcome": row["outcome"],
                "remaining_households": row["remaining_households"],
                "balanced": bool(row["is_balanced"]),
                "estimable": row["outcome"] != "not_estimable",
                "objective_difference_sum": row["objective_difference_sum"],
                "weighted_total_trips": row["weighted_total_trips"],
                "weighted_transit_trips": row["weighted_transit_trips"],
                "transit_share": row["transit_share"],
                "change_pp": row["change_pp"],
                "differences": (
                    [] if row["is_balanced"]
                    else json.loads(row["differences_json"] or "[]")
                ),
            }
            if row["outcome"] == "not_estimable":
                case["note"] = "剔除后加权总出行次数为零，分担率不可估"
            cases.append(case)

        changes = [
            case["change_pp"] for case in cases
            if case["change_pp"] is not None
        ]
        return {
            "analysis_id": analysis["id"],
            "status": "completed",
            "status_label": ANALYSIS_STATUS_LABELS["completed"],
            "job_id": analysis["source_job_id"],
            "respondent_version": analysis["respondent_version"],
            "target_version": analysis["target_version"],
            "sampling_group_count": analysis["sampling_group_count"],
            "full_sample": {
                "weighted_total_trips": analysis["full_weighted_total_trips"],
                "weighted_transit_trips":
                    analysis["full_weighted_transit_trips"],
                "transit_share": analysis["full_transit_share"],
                "estimable": bool(analysis["full_share_estimable"]),
            },
            "cases": cases,
            "sensitivity": {
                "estimable_cases": len(changes),
                "max_abs_change_pp": max(abs(c) for c in changes)
                if changes else None,
                "most_influential_group": max(
                    (
                        (case["excluded_group"], case["change_pp"])
                        for case in cases
                        if case["change_pp"] is not None
                    ),
                    key=lambda item: abs(item[1]),
                )[0] if changes else None,
            },
            "finished_at": analysis["finished_at"],
        }

