"""Every running job is read on each refresh and cached for the next start."""
import asyncio
import time
import unittest

from scnet_mcp.eta import eta_labels
from scnet_mcp.monitor import MAX_PROGRESS_JOBS, Job, Snapshot
from test_log_discovery import LogDiscoveryTests
from test_monitor import response

try:
    from scnet_mcp.widget import job_progress, memory_label, short_progress
except ImportError:  # tkinter is optional on headless systems
    job_progress = memory_label = short_progress = None


def queue(*rows):
    return "\n".join(f"{identifier}|calc|{state}|00:10|32|1|32G|node|2026-10-18T12:00:00|"
                     for identifier, state in rows)


def monitor_for(text, reader):
    monitor = LogDiscoveryTests.make_monitor(None, [response(queue=text)])
    monitor.fetch_progress = reader
    return monitor


class AllRunningJobsTests(unittest.TestCase):
    def test_each_running_job_gets_its_own_reading(self):
        seen = []

        async def reader(identifier, path):
            seen.append(identifier)
            return {"job_id": identifier, "program": "QE PW", "scf_iteration": len(identifier)}

        monitor = monitor_for(queue(("101", "RUNNING"), ("102_3", "RUNNING"), ("103", "PENDING")), reader)
        snapshot = asyncio.run(monitor.fetch(log_job_id="101"))
        self.assertEqual(seen[0], "101")  # the focused job is read first
        self.assertEqual(set(snapshot.job_progress), {"101", "102_3"})
        self.assertEqual(snapshot.progress["job_id"], "101")
        self.assertEqual(snapshot.job_progress["102_3"]["scf_iteration"], 5)

    def test_reads_are_bounded(self):
        rows = [(str(100+index), "RUNNING") for index in range(MAX_PROGRESS_JOBS+4)]

        async def reader(identifier, path):
            return {"job_id": identifier}

        snapshot = asyncio.run(monitor_for(queue(*rows), reader).fetch())
        self.assertEqual(len(snapshot.job_progress), MAX_PROGRESS_JOBS)
        self.assertIn(str(100+MAX_PROGRESS_JOBS+3), snapshot.job_progress)  # newest first

    def test_one_unreadable_job_does_not_hide_the_others(self):
        async def reader(identifier, path):
            if identifier == "102":
                raise ValueError("broken log")
            return {"job_id": identifier, "phase_label": "QE · SCF"}

        snapshot = asyncio.run(monitor_for(queue(("101", "RUNNING"), ("102", "RUNNING")), reader).fetch(log_job_id="101"))
        self.assertEqual(snapshot.job_progress["101"]["phase_label"], "QE · SCF")
        self.assertIn("暂不可读", snapshot.job_progress["102"]["log_status"])
        self.assertEqual(snapshot.warnings, [])  # only the focused job raises a warning

    def test_estimate_continues_per_job_from_the_cached_snapshot(self):
        now = time.time()
        previous = Snapshot([Job("102", "calc", "RUNNING", 5, in_queue=True)], "2026-10-18T12:00:00+0800",
                            received_at=now-60, job_progress={"102": {
                                "job_id": "102", "work_current": 10, "work_total": 100, "work_unit": "项",
                                "program": "Phonopy", "phase": "batch", "eta_samples": [[now-60, 10]]}})
        restored = Snapshot.from_dict(previous.to_dict())

        async def reader(identifier, path):
            return {"job_id": identifier, "work_current": 20 if identifier == "102" else 1, "work_total": 100,
                    "work_unit": "项", "program": "Phonopy", "phase": "batch"}

        monitor = monitor_for(queue(("101", "RUNNING"), ("102", "RUNNING")), reader)
        monitor.previous = restored
        snapshot = asyncio.run(monitor.fetch(log_job_id="101"))
        self.assertEqual(snapshot.job_progress["102"]["eta_state"], "estimated")
        self.assertEqual(snapshot.job_progress["101"]["eta_state"], "collecting")

    def test_finished_job_keeps_its_last_reading_without_an_estimate(self):
        old = Snapshot([Job("101", "calc", "RUNNING", 600, in_queue=True)], "2026-10-18T12:00:00+0800",
                       job_progress={"101": {"job_id": "101", "phase_label": "QE · SCF", "eta_state": "estimated",
                                             "eta_seconds": 100}})
        accounting = "101|calc|COMPLETED|700|32|1|32G|2026-10-18T10:00:00|2026-10-18T12:20:00|0:0"

        async def reader(identifier, path):
            return {"job_id": identifier}

        monitor = LogDiscoveryTests.make_monitor(None, [response(queue=queue(("102", "RUNNING")), accounting=accounting)])
        monitor.fetch_progress = reader
        monitor.previous = old
        snapshot = asyncio.run(monitor.fetch())
        self.assertEqual(snapshot.job_progress["101"]["phase_label"], "QE · SCF")
        self.assertEqual(snapshot.job_progress["101"]["eta_state"], "inactive")

    def test_cache_round_trip_and_legacy_cache(self):
        snapshot = Snapshot([], "2026-10-18T12:00:00+0800", job_progress={"101": {"job_id": "101"}})
        self.assertEqual(Snapshot.from_dict(snapshot.to_dict()).job_progress, {"101": {"job_id": "101"}})
        legacy = snapshot.to_dict()
        legacy.pop("job_progress")
        self.assertEqual(Snapshot.from_dict(legacy).job_progress, {})


class CachedEstimateTests(unittest.TestCase):
    def test_cached_estimate_counts_down_and_expires(self):
        progress = {"eta_state": "estimated", "eta_seconds": 3600, "eta_window_s": 600, "eta_rate": .1}
        value, note = eta_labels(progress, recent=False, running=True, age_s=600)
        self.assertEqual(value, "本阶段剩余约 50分 · 待同步")
        self.assertIn("10分前的估算", note)
        self.assertNotIn("/分", note)  # the old speed is not shown as current
        self.assertIn("等待同步", eta_labels(progress, recent=False, running=True, age_s=4000)[0])
        self.assertIn("等待同步", eta_labels(progress, recent=False, running=True)[0])

    def test_cached_array_estimate_counts_down(self):
        progress = {"eta_state": "unavailable", "array_eta_s": 7200, "array_task_typical_s": 1700,
                    "array_basis": 7, "array_running": 4}
        self.assertEqual(eta_labels(progress, recent=False, running=True, age_s=1800)[0],
                         "数组全部完成约需 1小时30分 · 待同步")

    @unittest.skipIf(short_progress is None, "tkinter is not available")
    def test_job_list_labels(self):
        self.assertEqual(short_progress({"scf_iteration": 12}), "SCF 12 步")
        self.assertEqual(short_progress({"work_current": 1, "work_total": 4}), "25%")
        self.assertEqual(short_progress({"native_error": True, "scf_iteration": 3}), "日志报错")
        self.assertEqual(short_progress({}), "读取中")
        legacy = Snapshot([], "2026-10-18T12:00:00+0800", progress={"job_id": "101", "iteration": 2})
        self.assertEqual(job_progress(legacy, "101")["iteration"], 2)
        self.assertEqual(job_progress(legacy, "102"), {})


@unittest.skipIf(memory_label is None, "tkinter unavailable")
class MemoryLabelTests(unittest.TestCase):
    def test_mem_zero_means_whole_node_not_zero_mib(self):
        # squeue %m and sacct ReqMem report --mem=0 as 0 (all memory of the node).
        for value in ("0", "0M", "0n", "0G"):
            self.assertEqual(memory_label(value), "整节点内存")
        self.assertEqual(memory_label("32G"), "32 GiB")
        self.assertEqual(memory_label("512M"), "512 MiB")
        self.assertEqual(memory_label(""), "—")


if __name__ == "__main__":
    unittest.main()
