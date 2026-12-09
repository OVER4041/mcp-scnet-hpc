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


if __name__ == "__main__":
    unittest.main()
