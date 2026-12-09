"""Read-only Slurm snapshots for the desktop widget; no remote agent required."""
import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import json
import math
from pathlib import Path
import re
from statistics import median
import time

from .bridge import Bridge, job_id
from .config import BridgeError, Settings
from .bridge import remote_path
from .log_discovery import (SCRIPT_MARKER, discovery_paths, discovery_recent, discovery_window, job_started,
                            log_read_script, read_log_records, scheduler_job_id)
from .eta import estimate_progress
from .calculation import parse_calculation, parse_sidecar, evidence_rank


TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY",
            "NODE_FAIL", "BOOT_FAIL", "PREEMPTED", "DEADLINE", "REVOKED"}
RUNNING = {"RUNNING", "COMPLETING", "STAGE_OUT"}
PENDING = {"PENDING", "CONFIGURING", "REQUEUED", "REQUEUE_HOLD", "RESV_DEL_HOLD"}
STATE_NAMES = {"RUNNING": "运行中", "PENDING": "排队中", "CONFIGURING": "启动中",
               "COMPLETING": "收尾中", "COMPLETED": "已完成", "FAILED": "失败",
               "CANCELLED": "已取消", "TIMEOUT": "超时", "OUT_OF_MEMORY": "内存不足",
               "NODE_FAIL": "节点故障", "PREEMPTED": "被抢占", "SUSPENDED": "已暂停",
               "UNKNOWN": "状态待确认"}
MARKERS = ("__SCNET_WIDGET_QUEUE__", "__SCNET_WIDGET_ACCOUNTING__",
           "__SCNET_WIDGET_WATCHED__", "__SCNET_WIDGET_LOG__", "__SCNET_WIDGET_END__")


def duration_seconds(text: str) -> int | None:
    """Slurm renders minutes:seconds, hours:minutes:seconds or days-hours:minutes:seconds."""
    text = text.strip()
    if not re.fullmatch(r"(?:\d+-)?\d+:\d{2}(?::\d{2})?", text):
        return None
    days, clock = text.split("-", 1) if "-" in text else ("0", text)
    parts = [int(value) for value in clock.split(":")]
    if len(parts) == 2:
        parts.insert(0, 0)
    return int(days)*86400 + parts[0]*3600 + parts[1]*60 + parts[2]


def duration_label(seconds: float | None, *, short: bool = False) -> str:
    if seconds is None:
        return "—"
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if short:
        return f"{hours}时{minutes:02d}分" if hours else f"{minutes}分{seconds:02d}秒"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def normalized_state(value: str) -> str:
    return value.strip().split(" ", 1)[0].rstrip("+") or "UNKNOWN"


def safe_text(value: str, maximum: int = 180) -> str:
    return "".join(c if ord(c) >= 32 else " " for c in value)[:maximum]


@dataclass
class Job:
    job_id: str
    name: str
    state: str
    elapsed_s: int | None
    cpus: int = 0
    nodes: int = 0
    memory: str = ""
    location: str = ""
    submitted: str = ""
    ended: str = ""
    exit_code: str = ""
    in_queue: bool = False

    @property
    def state_label(self) -> str:
        return STATE_NAMES.get(self.state, self.state)


@dataclass
class Snapshot:
    jobs: list[Job]
    remote_time: str
    accounting_available: bool = True
    progress: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    received_at: float = field(default_factory=time.time)
    received_monotonic: float = field(default_factory=time.monotonic)
    job_progress: dict = field(default_factory=dict)  # job_id -> progress, all running jobs

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("received_monotonic", None)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        return cls(jobs=[Job(**job) for job in data["jobs"]], remote_time=data["remote_time"],
                   accounting_available=data.get("accounting_available", False),
                   progress=data.get("progress", {}), job_progress=dict(data.get("job_progress") or {}),
                   warnings=data.get("warnings", []),
                   received_at=data.get("received_at", 0))

    def counts(self) -> dict:
        date = self.remote_time[:10]
        ended_today = [job for job in self.jobs if job.ended.startswith(date) and job.state in TERMINAL]
        return {"active": sum(job.in_queue for job in self.jobs),
                "running": sum(job.in_queue and job.state in RUNNING for job in self.jobs),
                "pending": sum(job.in_queue and job.state in PENDING for job in self.jobs),
                "completed": sum(job.state == "COMPLETED" for job in ended_today) if self.accounting_available else None,
                "failed": sum(job.state not in {"COMPLETED", "CANCELLED"} for job in ended_today) if self.accounting_available else None}


def parse_progress(text: str, path: str = "") -> dict:
    calculation = parse_calculation(text, path)
    if calculation:
        return calculation
    q = re.findall(r"Progression iq \(fine\)\s*=\s*(\d+)\s*/\s*(\d+)", text)
    iterations = re.findall(r"Iteration number:\s*(\d+)", text)
    errors = re.findall(r"([-+]?\d*\.\d+(?:[eEdD][-+]?\d+)?)\s+Max error", text)
    result = {}
    if q:
        current, total = map(int, q[-1])
        if 0 <= current <= total and total > 0:
            result.update(q_current=current, q_total=total)
    if iterations:
        result["iteration"] = int(iterations[-1])
    if errors:
        result["max_error"] = float(errors[-1].replace("D", "e").replace("d", "e"))
    if "maximum but did not converge" in text:
        result["iteration_not_converged"] = True
    if "Error in routine" in text:
        result["native_error"] = True
    if "Total program execution" in text:
        result["native_footer"] = True
    if re.search(r"^\s*Program EPW\b", text, re.M) and not (result.get("q_total") or result.get("iteration")):
        result.update(epw_stage(text))
        for axis in ("k", "q"):
            meshes = re.findall(rf"Size of {axis} point mesh for interpolation:\s*(\d+)", text)
            if meshes:
                result[f"epw_{axis}_mesh_size"] = int(meshes[-1])
        if result.get("phase") == "finished":
            result["native_footer"] = True
    return result


# EPW stages in program order; the marker found last in the visible log wins.
EPW_STAGES = (
    (r"Reading input from|Reading xml data", "initializing", "EPW · 初始化"),
    (r"Wannierization on|Initializing Wannier90|AMN calculated|MMN calculated", "wannier_overlaps", "EPW · Wannier 投影与重叠矩阵"),
    (r"Running Wannier90", "wannier90", "EPW · Wannier90 局域化"),
    (r"Calculating kgmap", "kgmap", "EPW · 计算 k 点映射"),
    (r"irreducible q point #|^\s*q\(\s*\d+\s*\)\s*=", "coarse_elph", "EPW · 粗网格电声矩阵"),
    (r"Velocity matrix elements|Inside velocity step", "velocity", "EPW · 速度矩阵元"),
    (r"Bloch2wane:", "bloch2wane", "EPW · 电子 Bloch→Wannier"),
    (r"Bloch2wanp:", "bloch2wanp", "EPW · 声子 Bloch→Wannier"),
    (r"Writing Hamiltonian, Dynamical matrix and EP vertex", "writing_wannier", "EPW · 写出 Wannier 表象"),
    (r"Reading Hamiltonian, Dynamical matrix and EP vertex|Finished reading Wann rep data", "checkpoint_loaded", "EPW · 已读 Wannier 数据"),
    (r"Size of [kq] point mesh for interpolation", "mesh_setup", "EPW · 准备细网格"),
    (r"We only need to compute", "fine_grid", "EPW · 细网格计算"),
    (r"Phonon \(Imaginary\) Self-Energy|^\s*ismear\s*=\s*\d+\s+iq\s*=", "phonon_selfenergy", "EPW · 声子自能（线宽）"),
    (r"^\s*JOB DONE\.|Total program execution", "finished", "EPW · 程序正常结束"),
)


def epw_stage(text: str) -> dict:
    position, phase, label = -1, "initializing", "EPW · 初始化"
    for pattern, name, caption in EPW_STAGES:
        for match in re.finditer(pattern, text, re.M):
            if match.start() >= position:
                position, phase, label = match.start(), name, caption
    result = {"program": "EPW", "phase": phase, "phase_label": label}
    if phase in {"bloch2wane", "bloch2wanp"}:
        counts = re.findall(rf"{'Bloch2wane' if phase == 'bloch2wane' else 'Bloch2wanp'}:\s*(\d+)\s*/\s*(\d+)", text)
        current, total = map(int, counts[-1])
        if 0 <= current <= total and total > 0:
            result.update(work_current=current, work_total=total,
                          work_unit="个 k 点" if phase == "bloch2wane" else "个 q 点")
    elif phase in {"fine_grid", "phonon_selfenergy"}:
        # Phonon self-energy reports each finished fine q as "ismear = 1 iq = 58 ...".
        done = re.findall(r"^\s*ismear\s*=\s*\d+\s+iq\s*=\s*(\d+)", text, re.M)
        totals = re.findall(r"We only need to compute\s+(\d+)\s+q-points", text)
        if done and totals:
            current, total = int(done[-1]), int(totals[-1])
            if 0 <= current <= total and total > 0:
                result.update(work_current=current, work_total=total, work_unit="个细网格 q 点")
    elif phase == "coarse_elph":
        done = re.findall(r"^\s*q\(\s*(\d+)\s*\)\s*=", text, re.M)
        irreducible = re.findall(r"irreducible q point #\s*(\d+)", text)
        if irreducible:
            result["irreducible_q"] = int(irreducible[-1])
        grid = dict(re.findall(r"\bnq([123])\s*=\s*(\d+)", text.rpartition("__SCNET_INPUT__")[2], re.I)) \
            if "__SCNET_INPUT__" in text else {}
        total = math.prod(int(grid[axis]) for axis in "123") if len(grid) == 3 else 0
        current = int(done[-1]) if done else 0
        if total and 0 <= current <= total:
            result.update(work_current=current, work_total=total, work_unit="个粗网格 q 点")
        elif current:
            result["coarse_q_done"] = current
    return result


def parse_snapshot(output: str, previous: Snapshot | None = None) -> Snapshot:
    sections = {}
    current = None
    for line in output.splitlines():
        if line in MARKERS:
            current = line
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    if any(marker not in sections for marker in MARKERS):
        raise BridgeError("状态返回不完整；保留上次记录")
    header = sections[MARKERS[0]]
    if not header or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}", header[0]):
        raise BridgeError("无法确认超算时间")
    remote_time = header[0]
    jobs = {}
    for marker in MARKERS[1:3]:
        for line in sections[marker]:
            if not line or line == "__ACCOUNTING_UNAVAILABLE__":
                continue
            values = line.split("|")
            if len(values) == 11 and values[-1] == "":
                values.pop()
            if len(values) != 10:
                raise BridgeError("调度记账格式异常；保留上次记录")
            identifier, name, state, elapsed, cpus, nodes, memory, submitted, ended, code = values
            if not re.fullmatch(r"[1-9]\d*(?:_\d+)?(?:\+\d+)?", identifier):
                continue  # Ignore .batch/.extern steps and unexpanded array parents.
            jobs[identifier] = Job(identifier, safe_text(name), normalized_state(state),
                int(elapsed) if elapsed.isdigit() else None, int(cpus or 0), int(nodes or 0),
                memory, submitted=submitted, ended=ended, exit_code=code)
    for line in header[1:]:
        if not line:
            continue
        values = line.split("|")
        if len(values) != 10:
            raise BridgeError("作业列表格式异常；保留上次记录")
        identifier, name, state, elapsed, cpus, nodes, memory, location, submitted, _ = values
        existing = jobs.get(identifier)
        jobs[identifier] = Job(safe_text(identifier), safe_text(name), normalized_state(state),
            duration_seconds(elapsed), int(cpus or 0), int(nodes or 0), memory,
            safe_text(location), submitted, in_queue=True)
        if existing:
            jobs[identifier].exit_code = existing.exit_code
    warnings = []
    if previous:
        for old in previous.jobs:
            if old.job_id not in jobs and (old.in_queue or old.state == "UNKNOWN"):
                jobs[old.job_id] = replace(old, state="UNKNOWN", in_queue=False)
                warnings.append(f"作业 {old.job_id} 离开队列，正在等待记账确认")
    available = "__ACCOUNTING_UNAVAILABLE__" not in sections[MARKERS[1]]
    if not available:
        warnings.append("今日历史记账暂不可用")
    return Snapshot(list(jobs.values()), remote_time, available,
                    parse_progress("\n".join(sections[MARKERS[3]])), warnings)


ARRAY_MARKER = "__SCNET_WIDGET_ARRAY__"
MAX_PROGRESS_JOBS = 8  # Running jobs whose logs are read on every refresh.
PROGRESS_CONCURRENCY = 3  # Parallel SSH sessions used for those reads.


def job_order(job: "Job") -> tuple[int, int]:
    parent, _, task = job.job_id.partition("_")
    return (int(parent) if parent.isdigit() else 0, int(task) if task.isdigit() else -1)


def array_script(parent: str) -> str:
    """All tasks of one array, including the compressed pending record."""
    return (f'sacct --allocations --user="$(id -un)" --jobs={parent} --starttime=1970-01-01 --endtime=now '
            '--parsable2 --noheader --format=JobID%64,State%40,ElapsedRaw 2>/dev/null | head -n 5000 || true\n')


def parse_array(text: str, identifier: str) -> dict:
    """Count array tasks by state; pending ranges such as 101_[11-24%6] are expanded."""
    parent, _, own = identifier.partition("_")
    tasks = {}
    for line in text.splitlines():
        values = line.split("|")
        if len(values) < 3 or not values[0].startswith(parent+"_"):
            continue
        rest, state, elapsed = values[0][len(parent)+1:], normalized_state(values[1]), values[2]
        if rest.isdigit():
            tasks[int(rest)] = (state, int(elapsed) if elapsed.isdigit() else None)
            continue
        if not rest.startswith("["):
            continue  # Job steps such as 101_3.batch.
        match = re.fullmatch(r"\[([\d,\-]+)(?:%\d+)?\]", rest)
        if not match:
            return {}  # An unreadable task range would make the total wrong.
        for part in match[1].split(","):
            low, _, high = part.partition("-")
            if not low.isdigit() or (high and not high.isdigit()):
                return {}
            low, high = int(low), int(high or low)
            if high < low or high-low > 100000:
                return {}
            for index in range(low, high+1):
                tasks.setdefault(index, (state, None))
    if not own.isdigit() or int(own) not in tasks:
        return {}  # Inconsistent accounting; do not show a partial count.
    states = [state for state, _ in tasks.values()]
    done = states.count("COMPLETED")
    running = [elapsed or 0 for state, elapsed in tasks.values() if state in RUNNING]
    failed = sum(state in TERMINAL and state != "COMPLETED" for state in states)
    pending = len(tasks)-done-len(running)-failed
    result = {"array_job_id": parent, "array_total": len(tasks), "array_done": done,
              "array_running": len(running), "array_pending": pending, "array_failed": failed}
    durations = sorted(elapsed for state, elapsed in tasks.values()
                       if state == "COMPLETED" and elapsed is not None and elapsed >= 60)
    if durations and running:
        # Remaining task-time divided by the tasks currently allowed to run together.
        typical = median(durations)
        remaining = pending*typical + sum(max(0, typical-elapsed) for elapsed in running)
        result.update(array_task_typical_s=round(typical), array_eta_s=round(remaining/len(running)),
                      array_basis=len(durations))
    return result


class SlurmMonitor:
    def __init__(self, settings: Settings, cluster: str, *, bridge=None):
        self.bridge = bridge or Bridge(settings)
        self.cluster = cluster
        self.bridge.cluster(cluster)
        self.previous = None
        self.log_locations = {}

    async def fetch_progress(self, identifier: str, log_path: str | None) -> dict:
        identifier = job_id(identifier)
        if log_path:
            directory, candidates, scheduler, recent, started = None, [remote_path(log_path)], None, [], None
        else:
            cached = self.log_locations.get(identifier)
            if cached is None or time.monotonic()-cached[0] > 300:
                metadata = await self.bridge.run(self.cluster,
                    'printf "%s\\n" "$root"\n'
                    f'widget_info=$(scontrol show job -o {identifier} 2>/dev/null) || widget_info=""\n'
                    'if test -n "$widget_info"; then printf "%s\\n" "$widget_info"; else\n'
                    f'sacct --allocations --user="$(id -un)" --jobs={identifier} --starttime=1970-01-01 --endtime=now --parsable2 --noheader --format=JobID%64,JobIDRaw%64,WorkDir%1024,Start,End 2>/dev/null | '
                    'while IFS="|" read -r widget_id widget_raw widget_work widget_start widget_end; do\n'
                    f'  if test "$widget_id" = "{identifier}"; then printf "JobId=%s ArrayJobId=%s ArrayTaskId=%s WorkDir=%s StartTime=%s EndTime=%s\\n" "$widget_raw" "${{widget_id%%_*}}" "${{widget_id#*_}}" "$widget_work" "$widget_start" "$widget_end"; fi\n'
                    'done || true\nfi\n'
                    'squeue --noheader --array --user="$(id -un)" --format="__WIDGET_DIR__%i|%Z" 2>/dev/null || true\n'
                    f"printf '%s\\n' '{SCRIPT_MARKER}'\n"
                    f'scontrol write batch_script {identifier} - 2>/dev/null | head -c 24576 || true\n')
                if metadata.truncated:
                    raise BridgeError("作业日志位置返回不完整")
                directory, candidates = discovery_paths(metadata.stdout, identifier)
                window = discovery_window(metadata.stdout, identifier)
                scheduler = scheduler_job_id(metadata.stdout, identifier)
                recent, started = discovery_recent(metadata.stdout, identifier), job_started(metadata.stdout)
                if directory is not None or candidates:
                    self.log_locations[identifier] = (time.monotonic(), directory, candidates, window, scheduler, recent, started)
            else:
                _, directory, candidates, window, scheduler, recent, started = cached
        progress = {"job_id": identifier, "log_source": "configured" if log_path else "automatic"}
        # Array tasks also report the whole array's completion; it shares the log round trip.
        parent = identifier.split("_", 1)[0] if re.fullmatch(r"[1-9]\d*_\d+", identifier) else None
        prefix = array_script(parent) + f"printf '%s\\n' '{ARRAY_MARKER}'\n" if parent else ""
        if not candidates and not directory:
            if parent:
                result = await self.bridge.run(self.cluster, prefix)
                progress.update(parse_array(result.stdout.partition(ARRAY_MARKER+"\n")[0], identifier))
            return {**progress, "log_status": "未发现日志位置，可在 job_logs 指定路径"}
        result = await self.bridge.run(self.cluster, prefix+log_read_script(identifier, directory, candidates,
                                       window=None if log_path else window,
                                       scheduler_id=None if log_path else scheduler,
                                       recent=recent, started=started))
        if result.truncated:
            raise BridgeError("日志返回超过读取上限")
        output = result.stdout
        if parent:
            summary, _, output = output.partition(ARRAY_MARKER+"\n")
            progress.update(parse_array(summary, identifier))
        records = read_log_records(output)
        if not records:
            return {**progress, "log_status": "等待当前作业创建日志"}
        parsed = [(path, modified, parse_sidecar(text, identifier) if path.endswith('monitor-progress.json')
                   else parse_progress(text, path)) for path, modified, text in records]
        # Prefer scientific progress over driver banners; follow the newest phase.
        # Progress from different files is never combined.
        path, _, values = max(parsed, key=lambda item: (evidence_rank(item[2]), item[1]))
        return {**progress, **values, "log_path": path,
                "log_status": "已读取计算阶段" if values else "已连接日志，等待可识别进度"}

    async def fetch(self, watched: list[str] = (), log_path: str | None = None, *, log_job_id: str | None = None, follow_active: bool = False) -> Snapshot:
        identifiers = list(dict.fromkeys(job_id(value) for value in watched))[:100]
        if self.previous:
            for job in self.previous.jobs:
                if (job.in_queue or job.state == "UNKNOWN") and re.fullmatch(r"[1-9]\d*(?:_\d+)?", job.job_id):
                    identifiers.append(job.job_id)
        identifiers = list(dict.fromkeys(identifiers))[:100]
        accounting = "--format=JobID%64,JobName%120,State%40,ElapsedRaw,AllocCPUS,AllocNodes,ReqMem,Submit,End,ExitCode"
        body = f'''printf '%s\\n' '{MARKERS[0]}'
date '+%Y-%m-%dT%H:%M:%S%z'
squeue --noheader --array --user="$(id -un)" --format='%i|%j|%T|%M|%C|%D|%m|%R|%V|'
printf '%s\\n' '{MARKERS[1]}'
if ! sacct --allocations --user="$(id -un)" --starttime="$(date +%F)" --endtime=now --parsable2 --noheader {accounting}; then
  printf '%s\\n' '__ACCOUNTING_UNAVAILABLE__'
fi
printf '%s\\n' '{MARKERS[2]}'
'''
        if identifiers:
            body += f'''if ! sacct --allocations --user="$(id -un)" --jobs={','.join(identifiers)} --starttime=1970-01-01 --endtime=now --parsable2 --noheader {accounting}; then
  printf '%s\\n' '__ACCOUNTING_UNAVAILABLE__'
fi
'''
        body += f"printf '%s\\n' '{MARKERS[3]}'\n"
        body += f"printf '\\n%s\\n' '{MARKERS[4]}'\n"
        result = await self.bridge.run(self.cluster, body)
        if result.truncated:
            raise BridgeError("返回数据超过上限，无法确认完整作业数；保留上次记录")
        snapshot = parse_snapshot(result.stdout, self.previous)
        chosen = next((job for job in snapshot.jobs if job.job_id == log_job_id), None)
        if chosen is None or (follow_active and chosen.state not in RUNNING):
            active = sorted((job for job in snapshot.jobs if job.in_queue),
                            key=lambda job: (job.state not in RUNNING, -int(job.job_id.split('_')[0])))
            chosen = next(iter(active), chosen)
        if chosen is None and snapshot.jobs:
            chosen = max(snapshot.jobs, key=lambda job: (job.ended, job.submitted))
        if chosen:
            # Every running job is read on each refresh, so switching focus or
            # reopening the window shows a stage and estimate straight from the cache.
            others = sorted((job for job in snapshot.jobs if job.in_queue and job.state in RUNNING
                             and job.job_id != chosen.job_id), key=job_order, reverse=True)
            targets = [chosen, *others[:MAX_PROGRESS_JOBS-1]]
            limit = asyncio.Semaphore(PROGRESS_CONCURRENCY)

            async def read(job):
                async with limit:
                    try:
                        return await self.fetch_progress(job.job_id, log_path if job.job_id == log_job_id else None)
                    except Exception as exc:  # One unreadable job must not hide the others.
                        if job is chosen:
                            snapshot.warnings.append(f"计算日志暂不可读：{safe_text(str(exc), 100)}")
                        return {"job_id": job.job_id, "log_status": "日志暂不可读，将自动重试"}

            results = await asyncio.gather(*(read(job) for job in targets))
            snapshot.received_at = time.time()
            snapshot.received_monotonic = time.monotonic()
            previous = self.previous
            old_jobs = {job.job_id: job for job in previous.jobs} if previous else {}
            for job, values in zip(targets, results):
                old_job = old_jobs.get(job.job_id)
                old_progress = None
                if old_job and old_job.in_queue and old_job.state in RUNNING:
                    old_progress = previous.job_progress.get(job.job_id) or (
                        previous.progress if previous.progress.get("job_id") == job.job_id else None)
                snapshot.job_progress[job.job_id] = estimate_progress(values, now=snapshot.received_at,
                    previous=old_progress, previous_at=previous.received_at if previous else None,
                    active=job.in_queue and job.state in RUNNING, elapsed_s=job.elapsed_s,
                    previous_elapsed_s=old_job.elapsed_s if old_job else None)
            # Keep the last reading of jobs that just left the run state, without an estimate.
            if previous:
                listed = {job.job_id: job for job in snapshot.jobs}
                for identifier, values in previous.job_progress.items():
                    job = listed.get(identifier)
                    if job and identifier not in snapshot.job_progress and not (job.in_queue and job.state in RUNNING):
                        snapshot.job_progress[identifier] = estimate_progress(values, now=snapshot.received_at, active=False)
            snapshot.progress = snapshot.job_progress[chosen.job_id]
        self.previous = snapshot
        return snapshot


def project_totals(ledger_path: Path | None, snapshot: Snapshot, advance: float = 0) -> tuple[float, float] | None:
    if ledger_path is None:
        return None
    try:
        ledger = json.loads(ledger_path.read_text("utf8"))
        live = {job.job_id: job for job in snapshot.jobs}
        elapsed = cores = 0.0
        seen = set()
        for job in ledger["jobs"]:
            identifier = job.get("id")
            if identifier in seen and identifier is not None:
                continue
            seen.add(identifier)
            seconds = job.get("actual_elapsed_s")
            if seconds is None:
                current = live.get(identifier)
                seconds = current.elapsed_s if current and current.elapsed_s is not None else job.get("observed_elapsed_s", 0)
                if current and current.in_queue and current.state in RUNNING:
                    seconds += advance
            elapsed += max(0, seconds)
            cores += max(0, seconds)*job.get("mpi_tasks", 0)/3600
        return elapsed, cores
    except (OSError, ValueError, TypeError, KeyError):
        return None


def pending_seconds(job: Job, snapshot: Snapshot, advance: float = 0) -> float | None:
    try:
        remote = datetime.strptime(snapshot.remote_time, "%Y-%m-%dT%H:%M:%S%z")
        submitted = datetime.fromisoformat(job.submitted).replace(tzinfo=remote.tzinfo)
        return max(0, (remote-submitted).total_seconds()+advance)
    except ValueError:
        return None
