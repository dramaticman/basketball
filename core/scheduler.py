"""账号调度：账号状态表、任务队列、跨进程锁。

去重语义（按需求确认）：
  1) 一次启动（一次 run_all.py）= 一个批次，同一批次里一个号只会被跑一次
     —— 靠队列 + 跨进程文件锁保证，不会出现两个实例抢同一个号。
  2) 跨批次：默认沿用当日账号状态（今天已经 ok / partial 的号不再进队列），
     要强制重跑用 --rerun-done。
  3) 失败不静默：写入状态表 + needs_human 清单 + 日志，批次内不重试，
     避免"失败→重试→再失败"把时间耗在坏号上。

崩溃恢复：队列里 running 状态的号在下次启动时放回 pending（进程被杀时正在跑的号）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date
from pathlib import Path

LOG = logging.getLogger("scheduler")

RESULT_OK = "ok"
RESULT_PARTIAL = "partial"       # 号跑了，但部分任务失败（已标记人工）
RESULT_LOGIN_FAILED = "login_failed"
RESULT_ENV_ERROR = "env_error"   # 设备/模拟器异常，号本身没跑
RETRYABLE = {RESULT_LOGIN_FAILED, RESULT_ENV_ERROR}
SKIP_RESULTS = {RESULT_OK, RESULT_PARTIAL}


class _FileLock:
    """跨进程互斥（Windows 下用 O_EXCL 创建锁文件，不需要 msvcrt）。"""

    def __init__(self, path: Path, timeout: float = 10.0, stale: float = 30.0):
        self.path = path
        self.timeout = timeout
        self.stale = stale

    def __enter__(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                # 持有者崩溃会留下锁文件，超时后视为失效
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError(f"获取锁超时: {self.path}")
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


class RunStore:
    def __init__(self, base_dir: Path, today: str | None = None):
        self.base = Path(base_dir)
        self.state_dir = self.base / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.today = today or date.today().isoformat()
        self.status_path = self.state_dir / "accounts_status.json"
        self.queue_path = self.state_dir / f"queue_{self.today}.json"
        self.lock_path = self.state_dir / "queue.lock"

    def _lock(self, timeout: float = 10.0) -> _FileLock:
        return _FileLock(self.lock_path, timeout=timeout)

    # ---------- 状态表 ----------

    def status_all(self) -> dict:
        if not self.status_path.exists():
            return {}
        try:
            return json.loads(self.status_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            LOG.warning("账号状态表损坏，按空表处理: %s", self.status_path)
            return {}

    def status_of(self, account: str) -> dict:
        return self.status_all().get(account) or {}

    def mark(self, account: str, result: str, *, failed: list[str] | None = None,
             duration: float | None = None, reason: str = "", inst: str = "",
             needs_human: bool = False) -> None:
        with self._lock():
            data = self.status_all()
            prev = data.get(account) or {}
            tries = int(prev.get("tries", 0)) + 1 if prev.get("date") == self.today else 1
            data[account] = {
                "date": self.today,
                "result": result,
                "failed_tasks": failed or [],
                "duration_s": round(duration, 1) if duration else prev.get("duration_s"),
                "inst": inst or prev.get("inst", ""),
                "tries": tries,
                "needs_human": bool(needs_human),
                "reason": reason,
            }
            self._write_json(self.status_path, data)

    def needs_human(self) -> dict:
        return {a: v for a, v in self.status_all().items() if v.get("needs_human")}

    # ---------- 判定 ----------

    def skip_reason(self, account: str, rerun_done: bool = False, max_tries: int = 2) -> str:
        """返回跳过原因；空字符串表示应该跑。"""
        st = self.status_of(account)
        if not st or st.get("date") != self.today:
            return ""
        res = st.get("result", "")
        if res in SKIP_RESULTS and not rerun_done:
            return f"今日已{('完成' if res == RESULT_OK else '跑过(部分失败)')}"
        if res in RETRYABLE and int(st.get("tries", 0)) >= max_tries:
            return f"已尝试 {st.get('tries')} 次仍失败"
        return ""

    # ---------- 队列 ----------

    def _write_json(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)   # 原子替换，避免半截文件

    def load_queue(self) -> dict | None:
        if not self.queue_path.exists():
            return None
        try:
            return json.loads(self.queue_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def create_queue(self, accounts: list[str], rerun_done: bool = False,
                     max_tries: int = 2) -> tuple[dict, list[tuple[str, str]]]:
        """生成当日队列，返回 (队列, [(被跳过的号, 原因)])。"""
        q = self.load_queue() or {}
        if q.get("date") == self.today and q.get("pending") is not None and not rerun_done:
            return q, []   # 已有当日队列，续跑
        pending: list[str] = []
        skipped: list[tuple[str, str]] = []
        for acc in accounts:
            why = self.skip_reason(acc, rerun_done=rerun_done, max_tries=max_tries)
            if why:
                skipped.append((acc, why))
            else:
                pending.append(acc)
        q = {"date": self.today, "pending": pending, "running": {}, "done": [], "failed": [],
             "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with self._lock():
            self._write_json(self.queue_path, q)
        return q, skipped

    def recover(self) -> int:
        """把上次残留的 running 号放回 pending（进程崩溃时留下的）。"""
        with self._lock():
            q = self.load_queue()
            if not q or q.get("date") != self.today or not q.get("running"):
                return 0
            moved = list(q["running"].keys())
            q["pending"] = moved + [a for a in q["pending"] if a not in moved]
            q["running"] = {}
            self._write_json(self.queue_path, q)
        if moved:
            LOG.warning("恢复上次中断的 %d 个号: %s", len(moved), ", ".join(moved))
        return len(moved)

    def take(self, inst_id: str) -> str | None:
        """原子取一个号。返回 None 表示队列已空。"""
        with self._lock():
            q = self.load_queue()
            if not q or not q.get("pending"):
                return None
            acc = q["pending"].pop(0)
            q.setdefault("running", {})[acc] = inst_id
            self._write_json(self.queue_path, q)
            return acc

    def finish(self, account: str, ok: bool) -> None:
        with self._lock():
            q = self.load_queue()
            if not q:
                return
            q.get("running", {}).pop(account, None)
            bucket = q.setdefault("done" if ok else "failed", [])
            if account not in bucket:
                bucket.append(account)
            self._write_json(self.queue_path, q)

    def progress(self) -> dict:
        q = self.load_queue() or {}
        return {
            "date": q.get("date"),
            "pending": len(q.get("pending") or []),
            "running": len(q.get("running") or {}),
            "done": len(q.get("done") or []),
            "failed": len(q.get("failed") or []),
        }
