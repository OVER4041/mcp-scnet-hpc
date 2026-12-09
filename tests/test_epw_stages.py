"""EPW Wannierization runs launched through a shell helper in a subdirectory."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest

from scnet_mcp.calculation import calculation_labels, evidence_rank
from scnet_mcp.log_discovery import (SCRIPT_MARKER, discovery_paths, discovery_recent, job_started,
                                     log_read_script, read_log_records)
from scnet_mcp.monitor import epw_stage, parse_progress
from test_environments import bash_executable

METADATA = ("/home/user\nJobId=101 WorkDir=/home/user/calc StartTime=2026-12-09T10:59:09 "
            "StdOut=/home/user/calc/epw-101.out\n")
SCRIPT = """set -euo pipefail
grep -q 'Staged 8 irreducible q points' coarse-100.out
mkdir -p coarse_k12
cd coarse_k12
if [[ ! -e pseudo ]]; then
    ln -s ../pseudo pseudo
fi
run() {
    local program=$1 input=$2 output=$3
    srun "$program" -in "$input" > "$output"
}
python prepare.py --relaxed-from ../01_vcrelax.out
run pw.x 02_scf.in 02_scf.out -npool 8
run epw.x epw_wannier.in epw_wannier.out -npool 32
"""
BANNER = "     Program EPW v.5.8.1 starts on  9Dec2026 at 11: 1:33 \n"
WANNIER = BANNER + "     Wannierization on 12 x 12 x 12 electronic grid\n     AMN calculated\n     Running Wannier90\n"
COARSE = WANNIER + """     Calculating kgmap
     irreducible q point #    4
        q(   20 ) = (  -0.1767767  -0.5303301   0.5303301 )
     irreducible q point #    5
        q(   35 ) = (  -0.5303301  -0.1767767  -0.5303301 )
"""
INPUT = "\n__SCNET_INPUT__ nq1 = 4 nq2 = 4 nq3 = 4 \n"


class ScriptDiscoveryTests(unittest.TestCase):
    def test_helper_arguments_after_cd_and_if_are_found(self):
        output = METADATA+SCRIPT_MARKER+"\n"+SCRIPT
        folder, candidates = discovery_paths(output, "101")
        self.assertEqual(folder, "calc")
        self.assertEqual(candidates, ["calc/epw-101.out"])
        recent = discovery_recent(output, "101")
        self.assertIn("calc/coarse_k12/epw_wannier.out", recent)
        self.assertIn("calc/coarse_k12/02_scf.out", recent)
        # Older files named by the script are listed but only read if rewritten during the job.
        self.assertIn("calc/01_vcrelax.out", recent)
        self.assertNotIn("calc/coarse_k12/$output", recent)
        self.assertEqual(job_started(output), "2026-12-09T10:59:09")

    def test_cd_inside_a_block_makes_the_directory_unknown(self):
        script = "if true; then\n  cd elsewhere\nfi\nrun epw.x in.in epw.out\ncd /home/user/calc/known\nrun epw.x in.in later.out\n"
        recent = discovery_recent(METADATA+SCRIPT_MARKER+"\n"+script, "101")
        self.assertEqual(recent, ["calc/known/later.out"])

    def test_read_script_guards_recent_files_by_job_start(self):
        body = log_read_script("101", "calc", [], recent=["calc/coarse_k12/epw_wannier.out"],
                               started="2026-12-09T10:59:09")
        self.assertIn("widget_started=$(date -d 2026-12-09T10:59:09", body)
        self.assertIn('-ge "$((widget_started-2))"', body)
        self.assertNotIn("calc/coarse_k12/epw_wannier.out", log_read_script("101", "calc", [],
                         recent=["calc/coarse_k12/epw_wannier.out"]))

    @unittest.skipUnless(bash_executable(), "bash is required")
    def test_generated_shell_reads_new_epw_log_with_banner_and_grid(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            work = root/"calc/coarse_k12"
            work.mkdir(parents=True)
            log = work/"epw_wannier.out"
            log.write_text("#"*3000+"\n"+COARSE+"x\n"*20+"q(  1 ) = (\n"*400, encoding="utf8")
            (work/"epw_wannier.in").write_text("&inputepw\n  nq1 = 4, nq2 = 4, nq3 = 4,\n/\n", encoding="utf8")
            old = root/"calc/01_vcrelax.out"
            old.write_text("old run\n", encoding="utf8")
            os.utime(old, (time.time()-7200, time.time()-7200))
            started = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time()-60))
            body = log_read_script("101", "calc", [], recent=["calc/01_vcrelax.out", "calc/coarse_k12/epw_wannier.out"],
                                   started=started)
            command = "set -eu\nexport LC_ALL=C\ncd "+shlex.quote(root.as_posix())+"\nroot=$(pwd -P)\n"+body
            result = subprocess.run([bash_executable()], input=command.encode(), capture_output=True,
                                    timeout=30, check=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
            records = read_log_records(result.stdout.decode("utf8").replace("\r\n", "\n"))
            self.assertEqual([path for path, _, _ in records], ["calc/coarse_k12/epw_wannier.out"])
            text = records[0][2]
            self.assertIn("Program EPW v.5.8.1", text)
            self.assertIn("__SCNET_INPUT__ nq1 = 4 nq2 = 4 nq3 = 4", text)
            # Mid-file stage lines come before the tail, so the tail's markers still win.
            self.assertLess(text.index("Wannierization on"), text.rindex("q(  1 ) = ("))


class EpwStageTests(unittest.TestCase):
    def test_stages_follow_the_last_marker(self):
        self.assertEqual(epw_stage(BANNER)["phase"], "initializing")
        self.assertEqual(epw_stage(WANNIER)["phase"], "wannier90")
        self.assertEqual(epw_stage(WANNIER+"     Calculating kgmap\n")["phase"], "kgmap")
        later = COARSE+"     Bloch2wane:         40 /         64\n"
        self.assertEqual((epw_stage(later)["phase"], epw_stage(later)["work_current"]), ("bloch2wane", 40))
        later += "     Bloch2wanp:          1 /          3\n"
        self.assertEqual(epw_stage(later)["work_total"], 3)
        later += "     Writing Hamiltonian, Dynamical matrix and EP vertex in Wann rep to file\n"
        self.assertEqual(epw_stage(later)["phase"], "writing_wannier")
        later += "     Size of q point mesh for interpolation:         81\n     We only need to compute       81 q-points\n"
        self.assertEqual(epw_stage(later)["phase"], "fine_grid")
        self.assertEqual(epw_stage(later+"     Total program execution\n")["phase"], "finished")

    def test_coarse_q_progress_uses_the_input_grid(self):
        progress = parse_progress(COARSE+INPUT, "calc/coarse_k12/epw_wannier.out")
        self.assertEqual((progress["work_current"], progress["work_total"], progress["irreducible_q"]), (35, 64, 5))
        title, value, note, fraction = calculation_labels(progress)
        self.assertEqual((title, value), ("EPW · 粗网格电声矩阵", "54.7%"))
        self.assertIn("35/64", note)
        self.assertIn("不可约 q #5", note)

    def test_coarse_q_without_input_reports_a_count_only(self):
        progress = parse_progress(COARSE, "epw.out")
        self.assertNotIn("work_total", progress)
        self.assertEqual(progress["coarse_q_done"], 35)
        self.assertEqual(calculation_labels(progress)[1], "已完成 35 个 q 点")

    def test_running_epw_outranks_an_earlier_finished_step(self):
        finished = parse_progress("     Program PWSCF v.7.3\n   JOB DONE.\n", "09_nscf.out")
        starting = parse_progress(BANNER, "epw_wannier.out")
        self.assertEqual(starting["phase"], "initializing")
        self.assertEqual(evidence_rank(finished), evidence_rank(starting))  # newest file decides
        self.assertGreater(evidence_rank(parse_progress(COARSE, "epw.out")), evidence_rank(finished))


LINEWIDTH_SCRIPT = """set -euo pipefail
py=/opt/python
project=$PWD
kfines=(96 144 144)
widths=(0.005 0.005 0.0025)
task=${SLURM_ARRAY_TASK_ID:?}
kfine=${kfines[$task]}
width=${widths[$task]}
fermi=$("$py" -B - "$project/mu.json" <<'PY'
import json, math, sys
d = json.load(open(sys.argv[1]))
if (d["grid"] != 96
        or d["T"] != 300):
    raise SystemExit("mismatch")
print(d["fermi"])
PY
)
run="$project/phe/lw_k${kfine}_b${width}"
if [[ -e $run ]]; then
    exit 2
fi
mkdir -p "$run.partial/out"
cd "$run.partial"
for path in crystal.fmt epwdata.fmt; do
    cp -- "$project/coarse_k12/$path" "$path"
done
srun epw.x -npool 32 -in epw_linewidth.in > epw_linewidth.out
cd "$project"
"""
SELFENERGY = BANNER + """     Size of q point mesh for interpolation:        255
     We only need to compute      255 q-points
     Phonon (Imaginary) Self-Energy in the Migdal Approximation
     ismear =     1 iq =      57 coord.:   0.65000  0.15000  0.00000 wt:   1.00000 Temp:  300.000K
     lambda___(   1 )=***************   gamma___=       0.000000 meV   omega=      9.6899 meV
     Number of (k,k+q) pairs on the Fermi surface:    13700 out of   884736
     ismear =     1 iq =      58 coord.:   0.70000  0.15000  0.00000 wt:   1.00000 Temp:  300.000K
"""


class LinewidthArrayTests(unittest.TestCase):
    def test_array_elements_and_required_variables_select_the_task_directory(self):
        for task, folder in (("0", "lw_k96_b0.005"), ("2", "lw_k144_b0.0025")):
            metadata = (f"/home/user\nJobId=20{task} ArrayJobId=100 ArrayTaskId={task} "
                        "WorkDir=/home/user/calc StartTime=2026-12-09T12:21:24\n")
            _, candidates = discovery_paths(metadata+SCRIPT_MARKER+"\n"+LINEWIDTH_SCRIPT, "100_"+task)
            self.assertEqual(candidates, [f"calc/phe/{folder}.partial/epw_linewidth.out"])

    def test_unknown_values_never_become_empty_path_parts(self):
        script = 'base=$(pwd)\nfirst=${UNSET:+x}\ncd "$base/$first"\nepw.x > epw.out\n'
        _, candidates = discovery_paths(METADATA+SCRIPT_MARKER+"\n"+script, "101")
        self.assertEqual(candidates, ["calc/epw-101.out"])
        script = 'name=${LABEL:-fallback}\ncd "$name"\nepw.x > epw.out\n'
        self.assertIn("calc/fallback/epw.out", discovery_paths(METADATA+SCRIPT_MARKER+"\n"+script, "101")[1])

    def test_phonon_self_energy_counts_fine_q_points(self):
        progress = parse_progress(SELFENERGY, "epw_linewidth.out")
        self.assertEqual(progress["phase_label"], "EPW · 声子自能（线宽）")
        self.assertEqual((progress["work_current"], progress["work_total"]), (58, 255))
        self.assertIn("已完成 58/255 个细网格 q 点", calculation_labels(progress)[2])
        self.assertEqual(epw_stage(SELFENERGY+"     Total program execution\n")["phase"], "finished")


class SlowCounterEstimateTests(unittest.TestCase):
    def test_one_step_every_few_minutes_gives_a_steady_estimate(self):
        from scnet_mcp.eta import estimate_progress
        result, labels = None, []
        for minute in range(0, 61):
            now = 10_000+minute*60
            current = 50+int(minute*60/150)  # one fine q point every 150 s
            progress = {"job_id": "1", "program": "EPW", "phase": "phonon_selfenergy",
                        "work_current": current, "work_total": 255}
            result = estimate_progress(progress, now=now, previous=result)
            labels.append(result["eta_state"])
        self.assertNotIn("stalled", labels[10:])
        self.assertEqual(result["eta_state"], "estimated")
        expected = (255-result["work_current"])*150
        self.assertLess(abs(result["eta_seconds"]-expected)/expected, 0.12)
        self.assertLessEqual(len(result["eta_samples"]), 32)
        from scnet_mcp.eta import eta_labels
        self.assertNotIn("误差较大", eta_labels(result, recent=True, running=True)[1])
        early = estimate_progress({"job_id": "1", "phase": "x", "work_current": 51, "work_total": 255}, now=10_200,
                                  previous=estimate_progress({"job_id": "1", "phase": "x", "work_current": 50,
                                                              "work_total": 255}, now=10_000))
        self.assertIn("仅 1 步，误差较大", eta_labels(early, recent=True, running=True)[1])

    def test_estimate_holds_between_slow_steps_and_waits_for_the_first(self):
        from scnet_mcp.eta import estimate_progress
        result, states, estimates = None, [], []
        for index in range(40):  # refresh every 97 s, one step every 330 s
            now = 10_000+index*97
            current = 22+int(index*97/330)
            result = estimate_progress({"job_id": "2", "phase": "phonon_selfenergy", "work_current": current,
                                        "work_total": 255}, now=now, previous=result)
            states.append(result["eta_state"])
            if result["eta_state"] == "estimated":
                estimates.append((current, result["eta_seconds"]))
        self.assertNotIn("stalled", states)  # waiting for the first step is not a stall
        # With the same count, later readings only count down (no sawtooth upward jumps).
        for (count_a, eta_a), (count_b, eta_b) in zip(estimates, estimates[1:]):
            if count_a == count_b:
                self.assertLessEqual(eta_b, eta_a)
        expected = (255-estimates[-1][0])*330
        self.assertLess(abs(estimates[-1][1]-expected)/expected, 0.12)

    def test_a_real_stop_is_still_reported_as_stalled(self):
        from scnet_mcp.eta import estimate_progress
        result = None
        for minute in range(0, 90):
            current = 50+min(minute, 40)*60//150  # stops after 40 minutes
            result = estimate_progress({"job_id": "1", "phase": "x", "work_current": current, "work_total": 255},
                                       now=10_000+minute*60, previous=result)
        self.assertEqual(result["eta_state"], "stalled")


if __name__ == "__main__":
    unittest.main()
