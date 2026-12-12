"""Estimate the remaining q-point phase from bounded recent observations."""
import math
from statistics import median


def _counter(progress):
    if "work_total" in progress:
        return {**progress, "q_current": progress.get("work_current"), "q_total": progress.get("work_total")}
    return progress


SHENGBTE_EPS, SHENGBTE_MAXITER = 1e-5, 1000  # ShengBTE defaults when CONTROL omits them


def _iteration_estimate(progress: dict, elapsed_s: int | None) -> dict | None:
    """Extrapolate an iterative solver from its own convergence history.

    The relative change is assumed to keep falling by its recent per-iteration
    ratio until it reaches eps; each iteration takes its recent typical time.
    """
    history = [item for item in progress.get("bte_history") or []
               if isinstance(item, list) and len(item) == 3]
    changes = [item[2] for item in history if isinstance(item[2], (int, float)) and item[2] > 0]
    timers = [item[1] for item in history if isinstance(item[1], (int, float))]
    if len(changes) < 2 or len(timers) < 2:
        return None
    eps = progress.get("bte_eps") or SHENGBTE_EPS
    maxiter = progress.get("bte_maxiter") or SHENGBTE_MAXITER
    iteration = progress["iteration"]
    ratios = [b/a for a, b in zip(changes, changes[1:])][-3:]
    ratio = math.exp(sum(map(math.log, ratios))/len(ratios))
    durations = [b-a for a, b in zip(timers, timers[1:]) if b > a][-3:]
    if not durations:
        return None
    per_iteration = median(durations)
    if changes[-1] <= eps:
        more = 0
    elif ratio >= 1:
        return {"eta_state": "iteration_diverging", "eta_ratio": ratio}
    else:
        more = math.ceil(math.log(eps/changes[-1])/math.log(ratio))
    more = max(0, min(more, maxiter-iteration))
    # Credit the iteration in progress: program time is close to the job's run time.
    running = min(per_iteration, max(0.0, (elapsed_s or 0)-timers[-1])) if elapsed_s else 0
    return {"eta_state": "iteration_estimated", "eta_seconds": max(0.0, more*per_iteration-running),
            "eta_iterations": more, "eta_iteration_s": per_iteration, "eta_ratio": ratio,
            "eta_eps": eps, "eta_basis": len(changes), "eta_capped": more == maxiter-iteration}


def _q_phase(progress):
    current, total = progress.get("q_current"), progress.get("q_total")
    return (type(current) is int and type(total) is int and 0 <= current <= total
            and total > 0 and not progress.get("iteration")
            and not progress.get("native_error") and not progress.get("native_footer"))


def estimate_progress(progress: dict, *, now: float, previous: dict | None = None,
                      previous_at: float | None = None, active: bool = True,
                      elapsed_s: int | None = None, previous_elapsed_s: int | None = None) -> dict:
    result = {key: value for key, value in progress.items() if not key.startswith("eta_")}
    progress = _counter(progress)
    previous = _counter(previous or {})
    if not active:
        return {**result, "eta_state": "inactive"}
    if progress.get("native_error"):
        return {**result, "eta_state": "error"}
    if progress.get("iteration_not_converged"):
        return {**result, "eta_state": "not_converged"}
    if progress.get("native_footer") and progress.get("program"):
        return {**result, "eta_state": "program_complete"}
    if progress.get("iteration"):
        estimate = _iteration_estimate(progress, elapsed_s)
        return {**result, **(estimate or {"eta_state": "iteration"})}
    if not _q_phase(progress):
        return {**result, "eta_state": "unavailable"}
    current, total = progress["q_current"], progress["q_total"]
    if current == total:
        return {**result, "eta_state": "phase_complete"}
    previous = previous or {}
    same_phase = (_q_phase(previous) and all(progress.get(key) == previous.get(key)
                  for key in ("job_id", "log_path", "q_total", "program", "phase", "phase_cycle", "temperature_k"))
                  and current >= previous["q_current"]
                  and not (elapsed_s is not None and previous_elapsed_s is not None
                           and elapsed_s < previous_elapsed_s))
    samples = []
    if same_phase:
        raw = previous.get("eta_samples", [])
        if not raw and previous_at is not None:
            raw = [[previous_at, previous["q_current"]]]
        for sample in raw[-32:]:
            if (not isinstance(sample, (list, tuple)) or len(sample) != 2
                    or not isinstance(sample[0], (int, float)) or not math.isfinite(sample[0])
                    or type(sample[1]) is not int or not 0 <= sample[1] <= current):
                samples = []
                break
            if samples and (sample[0] <= samples[-1][0] or sample[1] < samples[-1][1]):
                samples = []
                break
            samples.append([sample[0], sample[1]])
    intervals = [b[0]-a[0] for a, b in zip(samples, samples[1:])]
    # Plateaus are stored compactly, so the smallest recent gap is the refresh interval.
    interval = min(intervals[-5:]) if intervals else 60
    # Discard clock changes and long disconnected gaps; do not infer speed there.
    if samples and (now <= samples[-1][0] or now-samples[-1][0] > max(600, 4*interval)):
        samples = []
    samples.append([now, current])
    kept = [sample for sample in samples if sample[0] >= now-600]
    if kept[-1][1]-kept[0][1] < 5:
        # Slow counters (a step every few minutes) would give a speed from one or
        # two steps; keep up to an hour until five steps are in view.
        kept = [sample for sample in samples if sample[0] >= now-3600]
    # Keep only the first and last sample of a plateau, so 32 entries span many steps.
    samples = [sample for index, sample in enumerate(kept)
               if index in (0, len(kept)-1) or not kept[index-1][1] == sample[1] == kept[index+1][1]][-32:]
    result["eta_samples"] = samples
    steps = [b for a, b in zip(samples, samples[1:]) if b[1] > a[1]]  # [time seen, count]
    last_change = steps[-1][0] if steps else samples[0][0]
    # The wait before the first step seen is a lower bound on the step time.
    marks = [samples[0][0]]+[time for time, _ in steps]
    gaps = [b-a for a, b in zip(marks, marks[1:])]
    patience = min(600, max(180, 3*interval))
    if gaps:
        # A counter that normally steps every few minutes is not stalled between steps.
        patience = max(patience, min(1800, 2*median(gaps[-5:])))
    if now-last_change >= patience:
        return {**result, "eta_state": "stalled"}
    span = now-samples[0][0]
    advanced = current-samples[0][1]
    if span < 30 or advanced <= 0:
        return {**result, "eta_state": "collecting"}
    # From the first step seen (or the window start while only one is seen) to the
    # last step: a time-to-now rate would sag between steps and jump at the next one.
    anchor = steps[0] if len(steps) >= 2 else samples[0]
    typical = median(gaps[-5:]) if gaps else interval
    # Once the current step runs past 1.5x the usual step time, the plateau counts
    # (time-to-now rate), so a real slowdown raises the estimate before the next step.
    overdue = now-last_change > 1.5*typical
    if steps and not overdue and steps[-1][0] > anchor[0] and steps[-1][1] > anchor[1]:
        span = steps[-1][0]-anchor[0]
        speed = (steps[-1][1]-anchor[1])/span
        # The step in progress is credited, but never by more than one step.
        remaining = max(0.0, (total-current)/speed - min(now-last_change, 0.9/speed))
    else:
        speed = advanced/span
        remaining = (total-current)/speed
    return {**result, "eta_state": "estimated", "eta_seconds": remaining,
            "eta_rate": speed, "eta_window_s": span, "eta_steps": advanced}


def _span(seconds: float) -> str:
    minutes = max(1, math.ceil(seconds/60))
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    label = (f"{days}天" if days else "")+(f"{hours}小时" if hours else "")
    return label+(f"{minutes}分" if minutes else "")


def _array_estimate(progress: dict) -> bool:
    return (progress.get("eta_state") in {"unavailable", "iteration", "iteration_diverging", "phase_complete", "program_complete", None}
            and isinstance(progress.get("array_eta_s"), (int, float)))


def eta_labels(progress: dict, *, recent: bool, running: bool, age_s: float | None = None) -> tuple[str, str]:
    if not running:
        return "预计剩余：—", ""
    state = progress.get("eta_state")
    if not recent:
        # Cached or offline: count the last estimate down instead of hiding it,
        # but never show the old speed and never past the estimate itself.
        if state == "estimated":
            prefix, remaining = "本阶段剩余约 ", progress["eta_seconds"]
        elif state == "iteration_estimated":
            prefix, remaining = "收敛外推约 ", progress["eta_seconds"]
        elif _array_estimate(progress):
            prefix, remaining = "数组全部完成约需 ", progress["array_eta_s"]
        else:
            remaining = None
        if remaining is not None and age_s is not None and 0 <= age_s < remaining:
            return (prefix+_span(remaining-age_s)+" · 待同步",
                    f"{_span(age_s)}前的估算，已扣除经过时间；数据更新后重新估算")
        return "预计剩余：等待同步", "数据更新后继续估算"
    if state == "estimated":
        note = (f"最近 {max(1, math.ceil(progress['eta_window_s']/60))} 分钟速度 · "
                f"{progress['eta_rate']*60:,.1f} {progress.get('work_unit', '点')}/分")
        steps = progress.get("eta_steps")
        if isinstance(steps, int) and steps < 5:
            # One or two slow steps give a rough speed; say so instead of implying precision.
            note += f" · 仅 {steps} 步，误差较大"
        return ("本阶段剩余约 "+_span(progress["eta_seconds"]), note)
    if _array_estimate(progress):
        # Per-task progress has no known total; the array's finished tasks give a typical duration.
        return ("数组全部完成约需 "+_span(progress["array_eta_s"]),
                f"按 {progress.get('array_basis', 0)} 个已完成任务中位用时 {_span(progress['array_task_typical_s'])}"
                f" · {progress.get('array_running', 0)} 个并行估算")
    if state == "iteration_estimated":
        note = (f"还需约 {progress['eta_iterations']} 次迭代 · 每次约 {_span(progress['eta_iteration_s'])}"
                f" · 每次相对变化 ×{progress['eta_ratio']:.2f} → {progress['eta_eps']:.0e}")
        if progress.get("eta_capped"):
            note += " · 将达 maxiter 上限"
        if progress.get("eta_basis", 0) < 5:
            note += f" · 仅 {progress['eta_basis']} 次迭代，误差较大"
        return "收敛外推约 "+_span(progress["eta_seconds"]), note
    labels = {
        "iteration_diverging": ("预计剩余：暂无法估算", "相对变化未下降，无法外推收敛"),
        "collecting": ("预计剩余：采样中", "等待下一次进度变化"),
        "stalled": ("预计剩余：等待进度更新", "近期进度未推进，暂不估算"),
        "phase_complete": ("本阶段已完成", "等待后续阶段；总剩余时间未知"),
        "program_complete": ("程序已结束", "等待调度确认；物理收敛仍需核验"),
        "iteration": ("预计剩余：暂无法估算", "迭代收敛步数未知"),
        "error": ("预计剩余：暂停估算", "计算日志报告错误"),
        "not_converged": ("预计剩余：暂停估算", "日志报告未收敛，需检查结果"),
    }
    return labels.get(state, ("预计剩余：等待进度", "识别到有明确总量的阶段后估算"))
