# SCNet HPC MCP

## Windows desktop widget

Double-click `启动超算挂件.vbs` in a checkout, or run `scnet-widget --widget-config widget.local.json` after installation. The native Tk widget reuses the existing SSH configuration; it needs no remote installation or running Codex instance. Keep the local computer awake and connected. Python must include Tkinter.

It polls read-only every 60 seconds, with running/pending counts, today's completions/failures, selected-job runtime, requested memory, optional EPW stage progress, and elapsed/core hours of the listed jobs. Drag the title to move, expand for the job list, or change pinning and refresh interval in settings. Exiting never cancels a job. Known jobs entering a terminal state trigger a local banner and sound.

Copy `widget.example.json` to ignored `widget.local.json` to configure watched IDs and remote-relative log paths. Interrupted connections preserve the last snapshot and freeze interpolated timers. A job leaving the queue remains unconfirmed until accounting supplies its state. Today's counts use remote date and end time; arrays count individual tasks. Elapsed and core-hour totals cover the listed jobs (queued, running, ended today) as run time × allocated CPUs; requested memory is not live RSS. EPW progress is stage-specific rather than a total-runtime estimate.

Use `--once` to validate a live snapshot without a window. Private settings and cached data stay in ignored local files. The widget does not itself wake Codex or install login autostart.

English | [中文](README.md)

A local MCP server for SSH-accessible SCNet and other Slurm HPC clusters. No Codex, MCP server, or Python package installation is required on the cluster.

## Features

- 16 tools for connection checks, files, and Slurm jobs
- Reuses local OpenSSH configuration and keys
- Strict host-key verification and noninteractive authentication
- Binary streaming over SSH without requiring SFTP
- Scoped file paths, explicit overwrite, bounded output, and timeouts
- Durable SQLite submission records to prevent retrying the same request ID
- Optional arbitrary Bash command tool, disabled by default

## Setup

Requirements: Python 3.11+, OpenSSH, uv, and Codex CLI when using the registration scripts.

1. Configure an SSH alias called scnet using your platform-provided host, port, username, and key. Verify it with ssh scnet.
2. Run uv sync --locked in the cloned repository.
3. Copy config.example.toml to config.toml.
4. Set local_root to the local project directory, ssh_host to your SSH alias, and remote_root to "~" or an existing remote project directory.
5. On Windows run ./install-codex.ps1. On macOS/Linux run bash ./install-codex.sh.
6. Restart the MCP connection or open a new Codex chat. The server name is scnet-hpc.

The registration scripts generate absolute paths from the cloned directory. They preserve any existing server with the same name. See codex-config.example.toml for manual configuration.

Private configuration, keys, runtime state, verification reports, and virtual environments are excluded from Git.

## Tools

list_clusters, check_connection, list_files, read_file, write_file, upload_file, download_file, list_partitions, list_jobs, job_details, submission_record, submit_job, cancel_job, list_environments, check_environment, preview_job.

Set allow_remote_commands=true to expose run_command as an additional tool.

Remote paths and workdir are relative to remote_root. Local paths are relative to local_root or absolute paths within that root. File tools reject path traversal and symlinks escaping the configured roots. These checks are not a process sandbox: submitted scripts and optional raw commands have the SSH account's permissions.

Heavy computation belongs in Slurm jobs. Submitting jobs consumes the cluster's compute allocation.

## Software environments

Configure optional profiles under [clusters.scnet.environments.NAME]. A profile contains a description, a setup array of trusted single-line shell commands, and an executables mapping whose keys match executable filenames and values are absolute remote paths. See the commented QE and EPW examples in config.example.toml.

Use list_environments, check_environment, and preview_job first, then pass environment="qe" or environment="epw" to submit_job. Omitting environment preserves the original submission behavior. The optional run_command tool also accepts environment.

Setup is inserted after the leading comments and all initial #SBATCH directives, before the original commands. It runs inside the batch job on the compute node. The generated script is sent through sbatch standard input, without modifying its source file. Scripts must use UTF-8 and a Bash shebang; CRLF is normalized to LF. If no job name is provided, the original filename is retained as the job name.

Nounset is temporarily disabled while loading vendor environment files, then restored. Failed setup or a missing configured executable stops execution. Later module/source commands in the original script can override the selected environment; preview reports these as warnings. Prefer scripts containing only resource directives and computation commands.

The warning scan skips common Bash here-document payloads, including quoted delimiters, tab-stripping <<- forms, and multiple payloads. Embedded Python assignments such as source = ... no longer trigger environment warnings. Actual later commands still report their original line numbers. This advisory scan is not a complete Bash parser or a security boundary.

Profiles are trusted local configuration, not a process sandbox. Loading a setup script can perform the initialization actions defined by that script. check_environment loads the profile but never launches the configured scientific programs.

The environment name and configuration participate in request deduplication. Do not reuse a request ID after changing its environment. Restart the MCP connection after configuring profiles.

## Submission deduplication

Use one stable, unique request_id for each intended submission. A repeated successful request returns the saved job ID, including after restarting the MCP server.

Records are stored in state_dir/submissions.sqlite3. Requests left submitting or uncertain are not automatically retried. Inspect the queue and submission_record before using a new ID. Deduplication is scoped to the same cluster, request ID, and state database; different IDs or external submission channels can still create duplicate jobs.

Completed job lookup depends on cluster accounting through sacct.

## Diagnosing failed jobs

job_details preserves the scheduler's recorded state. A scientific program may finish successfully before a validation or post-processing command makes the batch script fail. Check Slurm ExitCode, the earliest error, the program log, and its captured process return code together; do not replace FAILED based on a single completion string.

EPW 5.8.1 uses its own completion messages rather than QE's JOB DONE. A PH time-limit stop can preserve restart data without completing the requested phase. The [qe-epw skill](https://github.com/OVER4041/qe-epw-skill) provides version-specific basic checkpoint and completion checks through check_runtime.py; downloaded logs can be checked locally without installing Codex or additional Python packages on the cluster.

For MPI failures before program startup, verify the selected launcher, libraries, and scheduler integration. A single-node fallback needs validation on the allocated node and is not a general profile default. MCP does not switch MPI or resubmit jobs automatically.

## Defaults and requirements

- Operation timeout: 30 seconds; transfer timeout: 300 seconds
- Text output: 64 KiB; file transfer: 1 GiB
- Remote Bash and GNU realpath, find, mktemp, head, tail, cat, stat; hard-link support for non-overwriting writes
- Existing SSH key or agent authentication; unknown host keys and password prompts are not automatically accepted
- Single-file transfers; archive directories locally before uploading
- Multiple clusters supported through additional configuration tables

## Validation

    uv run --locked python -m unittest discover -s tests -v
    uv run --locked python scripts/verify.py --config config.example.toml
    uv run --locked python scripts/verify.py --live --config config.toml
    uv build

The live check queries the cluster and verifies temporary text and binary transfers. It removes its own test files and never submits or cancels jobs.

Windows registration forwards ordinary OS environment variables needed by OpenSSH. No API token is included in the server configuration.

The current offline run executed 33 unit tests: 32 passed and one Windows symlink-permission check was skipped. The MCP protocol check passed and discovered 16 tools. See [CHANGELOG.md](CHANGELOG.md) for updates.

## Direct commands without AI

From PowerShell in this repository, run `./scnet.ps1 -Command 'pwd'`, or `./scnet.ps1` for a prompt (`/exit` quits). After `uv sync --locked`, use `uv run --locked scnet --config config.toml -c 'pwd'`. The CLI shares SSH configuration, host verification, timeouts and output limits with MCP, without calling a model. Each command has a fresh session; use `--workdir` and `--environment` for a fixed directory and software profile. Quote Bash commands in the local shell. This is buffered command execution, not a PTY.

This human-operated entry point does not enable MCP's optional run_command tool or require allow_remote_commands. Commands have the SSH account's permissions; directory guards are not a sandbox. Direct sbatch bypasses request_id deduplication. Never automatically retry after a timeout or interruption. This terminal prefix cannot register a model-free slash command in the Codex chat composer.
