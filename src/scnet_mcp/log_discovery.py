"""Bounded log discovery. Submitted scripts are parsed as text, never executed."""
from pathlib import PurePosixPath
import posixpath
import re
import shlex

from .bridge import quote
from .environments import _heredocs

SCRIPT_MARKER = "__SCNET_WIDGET_SCRIPT__"


def relative_path(value: str, root: str, directory: str = "") -> str | None:
    if not value or any(ord(c) < 32 for c in value) or "\\" in value:
        return None
    path = posixpath.normpath(posixpath.join(root, directory, value))
    if not path.startswith(root.rstrip("/")+"/"):
        return None
    return posixpath.relpath(path, root)


def _fields(output: str) -> dict:
    header = output.partition(SCRIPT_MARKER+"\n")[0]
    metadata = header.partition("\n")[2].partition("\n")[0]
    return dict(re.findall(r"(?:^|\s)([A-Za-z][A-Za-z0-9]*)=(.*?)(?=\s[A-Za-z][A-Za-z0-9]*=|$)", metadata.strip()))


def scheduler_job_id(output: str, identifier: str) -> str | None:
    """The numeric JobId Slurm exports as SLURM_JOB_ID inside the allocation.

    Array tasks are displayed as <parent>_<task> but each task runs under its
    own JobId; drivers often embed that number in file names.
    """
    fields = _fields(output)
    raw = fields.get("JobId", "").strip()
    if not re.fullmatch(r"[1-9]\d*", raw):
        return None
    if re.fullmatch(r"[1-9]\d*", identifier):
        return raw if raw == identifier else None
    match = re.fullmatch(r"([1-9]\d*)_(\d+)", identifier)
    if not match or fields.get("ArrayJobId", "").strip() != match[1] or fields.get("ArrayTaskId", "").strip() != match[2]:
        return None  # A pending task reports the parent record; never guess.
    return raw


def discovery_paths(output: str, identifier: str) -> tuple[str | None, list[str]]:
    """Resolve scheduler paths and simple stdout redirects without shell evaluation."""
    directory, candidates, _ = _scan(output, identifier)
    return directory, candidates


def discovery_recent(output: str, identifier: str) -> list[str]:
    """Log-like literal arguments, e.g. `run epw.x in.in epw.out` where a shell
    function performs the redirect. They are only read if written since the job
    started, so an older run's output with the same name is never shown."""
    return _scan(output, identifier)[2]


def job_started(output: str) -> str | None:
    start = re.search(r"\bStartTime=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", output.partition(SCRIPT_MARKER+"\n")[0])
    return start[1] if start else None


BLOCK_OPEN = {"if", "for", "while", "until", "case", "select", "{"}
BLOCK_CLOSE = {"fi", "done", "esac", "}"}


def _scan(output: str, identifier: str) -> tuple[str | None, list[str], list[str]]:
    header, _, script = output.partition(SCRIPT_MARKER+"\n")
    root, _, metadata = header.partition("\n")
    if not root.startswith("/") or root == "/":
        return None, [], []
    fields = dict(re.findall(r"(?:^|\s)([A-Za-z][A-Za-z0-9]*)=(.*?)(?=\s[A-Za-z][A-Za-z0-9]*=|$)", metadata.strip()))
    work = fields.get("WorkDir", "")
    directory = relative_path(work, root) if work.startswith("/") else None
    # WorkDir equal to remote_root is valid, but scanning the entire home is not.
    if posixpath.normpath(work) == root:
        directory = "."
    candidates = []
    scheduler = scheduler_job_id(output, identifier) or identifier
    variables = {"SLURM_JOB_ID": scheduler, "SLURM_JOBID": scheduler,
                 "SLURM_SUBMIT_DIR": work, "PWD": work}
    if "_" in identifier:
        variables["SLURM_ARRAY_JOB_ID"], variables["SLURM_ARRAY_TASK_ID"] = identifier.split("_", 1)

    arrays = {}  # name=(a b c) with literal elements, for ${name[$task]}

    def lookup(match):
        name, index, operator, default, plain = match.groups()
        if plain:
            value = variables.get(plain)
        elif index is not None:
            index = index.strip()
            index = variables.get(index.strip("${}")) if not index.isdigit() else index
            values = arrays.get(name)
            value = (values[int(index)] if values and index and index.isdigit()
                     and int(index) < len(values) else None)
        else:
            value = variables.get(name)
            # ${VAR:-default}: a literal default stands in for an unset variable.
            if operator in {":-", "-", ":=", "="} and not value and default and "$" not in default:
                value = default
            elif operator in {":+", "+"}:
                value = None  # Alternate-value expansion is not resolved.
        return value if value else "$UNKNOWN"

    def expand(value):
        value = re.sub(r"\$\{([A-Za-z_]\w*)(?:\[([^\]]+)\])?(?:(:?[-?=+])([^}]*))?\}|\$([A-Za-z_]\w*)", lookup, value)
        return value if not any(c in value for c in "$`*?\n") else ""

    cwd = directory
    recent = []
    depth = 0
    heredocs = []
    # Only straight-line literal assignments/cd and simple redirects are supported.
    # A cd inside control flow or a function body makes cwd unknown until another
    # literal absolute cd; blocks without cd keep the current directory.
    for line in script.replace("\\\n", " ").splitlines():
        if heredocs:  # Embedded Python or input text is data, not shell.
            delimiter, strip_tabs = heredocs[0]
            if (line.lstrip("\t") if strip_tabs else line).rstrip("\r") == delimiter:
                heredocs.pop(0)
            continue
        heredocs.extend(_heredocs(line))
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            continue
        if not tokens:
            continue
        opened = sum(token in BLOCK_OPEN or token == "function" for token in tokens)
        closed = sum(token in BLOCK_CLOSE for token in tokens)
        inside = depth > 0 or opened > 0
        depth = max(0, depth+opened-closed)
        if inside and "cd" in tokens:
            cwd = None
            continue
        if tokens[0] in BLOCK_OPEN or tokens[0] == "function" or re.fullmatch(r"[A-Za-z_]\w*\(\)", tokens[0]):
            continue
        assignment = re.fullmatch(r"(?:export\s+|readonly\s+)?([A-Za-z_]\w*)=(.*)", line)
        if assignment:
            name, value = assignment[1], assignment[2]
            listing = re.fullmatch(r"\((.*)\)\s*(?:#.*)?", value)
            try:
                if listing:
                    items = [expand(item) for item in shlex.split(listing[1], comments=True)]
                    arrays[name] = items if all(items) else None
                else:
                    values = shlex.split(value, comments=True)
                    # Anything unresolved becomes unknown, never an empty path part.
                    variables[name] = expand(values[0]) if len(values) == 1 else ""
            except ValueError:
                variables[name] = ""
        if tokens[0] == "cd":
            target = expand(tokens[-1])
            cwd = relative_path(target, root, cwd or "") if target and (cwd is not None or target.startswith("/")) else None
            continue
        if cwd is None:
            continue
        # A lexer separates attached redirects too, while keeping quoted paths intact.
        lexer = shlex.shlex(line, posix=True, punctuation_chars="<>;&|")
        lexer.whitespace_split = True
        try:
            parts = list(lexer)
        except ValueError:
            continue
        for index, token in enumerate(parts[:-1]):
            if token not in {">", ">>", "&>"} or (index and parts[index-1] == "2"):
                continue
            target = expand(parts[index+1])
            path = relative_path(target, root, cwd) if target else None
            if path and PurePosixPath(path).suffix.lower() in {".out", ".log", ".txt"}:
                candidates.append(path)
        if depth == 0 and not inside:
            for token in tokens[1:]:
                value = expand(token) if not token.startswith("-") else ""
                path = relative_path(value, root, cwd) if value else None
                if path and PurePosixPath(path).suffix.lower() in {".out", ".log"}:
                    recent.append(path)
    for key in ("StdOut", "StdErr"):
        target = fields.get(key, "").replace("%j", identifier)
        if "_" in identifier:
            parent, task = identifier.split("_", 1)
            target = target.replace("%A", parent).replace("%a", task)
        path = relative_path(target, root, directory or "") if target and "%" not in target else None
        if path:
            candidates.append(path)
    candidates = list(dict.fromkeys(candidates))[-6:]
    recent = [path for path in dict.fromkeys(recent) if path not in candidates][-12:]
    return directory, candidates, recent


def discovery_window(output: str, identifier: str) -> tuple[str, str] | None:
    header = output.partition(SCRIPT_MARKER+"\n")[0]
    start = re.search(r"\bStartTime=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", header)
    end = re.search(r"\bEndTime=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", header)
    work = re.search(r"\bWorkDir=(.*?)(?=\s[A-Za-z][A-Za-z0-9]*=|\n|$)", header)
    if not start or not work:
        return None
    for job, folder in re.findall(r"^__WIDGET_DIR__(\S+)\|(.*)$", header, re.M):
        if job != identifier and folder.strip() == work[1].strip():
            return None  # Fixed filenames cannot be attributed in a shared live directory.
    return start[1], end[1] if end else ""


def log_read_script(identifier: str, directory: str | None, candidates: list[str], *, window=None,
                    scheduler_id: str | None = None, recent: list[str] = (), started: str | None = None) -> str:
    """Read at most six small tails, checking real paths including symlinks."""
    body = r'''
widget_read_log() {
  local file
  file=$(realpath -e -- "$1" 2>/dev/null) || return 0
  case "$file" in "$root"/*) ;; *) return 0;; esac
  test -f "$file" && test -r "$file" || return 0
  printf '%s\0%s\0' "${file#"$root"/}" "$(stat -c %Y -- "$file")"
  # NUL bytes would break the record protocol; strip them from every tail.
  {
  if [[ "$file" == */monitor-progress.json ]]; then
    head -c 8192 -- "$file"
  elif test "$(stat -c %s -- "$file")" -gt 8192; then
    head -c 2048 -- "$file"
    printf '\n'
    # Long ASCII banners (EPW) push the program line past the head.
    head -c 16384 -- "$file" | grep -m 1 -aE '^[[:space:]]*Program [A-Za-z0-9]+ v' | cut -c 1-120 || true
    # EPW prints stage totals once, mid-file; keep them ahead of the tail so the
    # tail's own stage markers still win.
    if head -c 16384 -- "$file" | grep -q 'Program EPW'; then
      head -c 4194304 -- "$file" | grep -aE 'Size of [kq] point mesh for interpolation|We only need to compute|Self-Energy in the Migdal|Wannierization on' |
        tail -n 6 | cut -c 1-120 || true
    fi
    tail -c 6144 -- "$file" | tail -n 160
  else
    cat -- "$file"
  fi
  # EPW never prints the coarse q grid; take nq1..nq3 from the same-named input.
  local input="${file%.*}.in" real
  if [[ "$file" != "$input" ]] && head -c 16384 -- "$file" | grep -q 'Program EPW'; then
    real=$(realpath -e -- "$input" 2>/dev/null) || real=''
    case "$real" in "$root"/*)
      if test -f "$real" && test "$(stat -c %s -- "$real")" -le 65536; then
        printf '\n__SCNET_INPUT__ %s\n' "$(grep -ioE '\bnq[123][[:space:]]*=[[:space:]]*[0-9]+' -- "$real" | head -n 3 | tr '\n' ' ')"
      fi;;
    esac
  fi
  # ShengBTE prints neither its convergence threshold nor iteration limit; take
  # eps and maxiter from CONTROL next to the log.
  if head -c 16384 -- "$file" | grep -qaE '^[[:space:]]*ShengBTE[[:space:]]+[0-9]'; then
    real=$(realpath -e -- "$(dirname -- "$file")/CONTROL" 2>/dev/null) || real=''
    case "$real" in "$root"/*)
      if test -f "$real" && test "$(stat -c %s -- "$real")" -le 65536; then
        printf '\n__SCNET_CONTROL__ %s\n' "$(grep -ioE '\b(eps|maxiter)[[:space:]]*=[[:space:]]*[-+0-9.eEdD]+' -- "$real" | head -n 2 | tr '\n' ' ')"
      fi;;
    esac
  fi
  } | tr -d '\000'
  printf '\0'
}
'''
    if window:
        start, end = window
        body += f"widget_since=$(date -d {quote(start)} +%s 2>/dev/null) || widget_since=0\n"
        body += f"widget_until=$(date -d {quote(end)} +%s 2>/dev/null) || widget_until=0\n" if end else "widget_until=0\n"
    if recent and started:
        body += f"widget_started=$(date -d {quote(started)} +%s 2>/dev/null) || widget_started=0\n"
    # Explicit/scheduler paths and job-id-matched files are sorted together by mtime.
    body += "{\n"
    for path in candidates:
        body += f"printf '%s\\0' {quote(path)}\n"
    if started:
        for path in recent:
            # Named by this job's script, but only once rewritten during this job.
            body += (f"if test \"$widget_started\" -gt 0 && test -f {quote(path)} && "
                     f"test \"$(stat -c %Y -- {quote(path)})\" -ge \"$((widget_started-2))\"; then "
                     f"printf '%s\\0' {quote(path)}; fi\n")
    if directory and directory != ".":
        # Drivers can give each allocation its own directory under runs/.
        # The directory name ties fixed filenames to one job even in a shared WorkDir.
        body += f'''widget_runs=$(realpath -e -- {quote(directory+"/runs")} 2>/dev/null) || widget_runs=''
case "$widget_runs" in "$root"/*)
  if test -d "$widget_runs"; then
    find "$widget_runs" -mindepth 1 -maxdepth 1 -type d -name '*{identifier}*' -print0 2>/dev/null |
    while IFS= read -r -d '' widget_run; do
      widget_name=${{widget_run##*/}}
      if [[ "$widget_name" =~ (^|[-_]){identifier}(-r[0-9]+)?$ ]]; then
        find "$widget_run" -maxdepth 1 -type f \\( -name '*.out' -o -name '*.log' -o -name '*.err' -o -name 'monitor-progress.json' \\) -print0 2>/dev/null
      fi
    done
  fi;;
esac
'''
        if scheduler_id and re.fullmatch(r"[1-9]\d*", scheduler_id):
            # Drivers may write numbered attempts below WorkDir, e.g.
            # qe/disp0006.<SLURM_JOB_ID>.attempt.XXXXXX, with no log suffix.
            # Bounded depth, heavy scratch trees pruned, inputs and binaries skipped.
            body += f'''widget_tree=$(realpath -e -- {quote(directory)} 2>/dev/null) || widget_tree=''
case "$widget_tree" in "$root"/*)
  if test -d "$widget_tree"; then
    find "$widget_tree" -mindepth 1 -maxdepth 4 \\( -type d \\( -name scratch -o -name tmp -o -name '*.save' -o -name '_ph*' -o -name '.?*' -o -name __pycache__ \\) -prune \\) -o \\
      -type f -size +0 -name '*{scheduler_id}*' \\
      ! \\( -name '*.in' -o -name '*.slurm' -o -name '*.sh' -o -name '*.py' -o -name '*.json' -o -name '*.xml' -o -name '*.upf' -o -name '*.UPF' -o -name '*.dat' -o -name '*.npy' -o -name '*.h5' -o -name '*.hdf5' \\) \\
      -print0 2>/dev/null |
    while IFS= read -r -d '' widget_file; do
      widget_name=${{widget_file##*/}}
      [[ "$widget_name" =~ (^|[^0-9]){scheduler_id}([^0-9]|$) ]] || continue
      head -c 4096 -- "$widget_file" | grep -qI . || continue
      printf '%s\\0' "$widget_file"
    done
  fi;;
esac
'''
        for folder in (directory, directory+"/logs"):
            body += f'''widget_dir=$(realpath -e -- {quote(folder)} 2>/dev/null) || widget_dir=''
case "$widget_dir" in "$root"/*)
  if test -d "$widget_dir"; then
    find "$widget_dir" -maxdepth 1 -type f \
      \\( -name '*.out' -o -name '*.log' -o -name '*.txt' -o -name '*.err' \\) \
      -name '*{identifier}*' -print0 2>/dev/null |
    while IFS= read -r -d '' widget_file; do
      widget_name=${{widget_file##*/}}
      if [[ "$widget_name" =~ (^|[^0-9]){identifier}([^0-9]|$) ]]; then
        printf '%s\\0' "$widget_file"
      fi
    done
  fi;;
esac
'''
            if window:
                body += f'''if test "$widget_since" -gt 0 && test -d "$widget_dir"; then
case "$widget_dir" in "$root"/*)
  find "$widget_dir" -maxdepth 1 -type f \\( -name '*.out' -o -name '*.log' -o -name '*.err' -o -name 'monitor-progress.json' \\) -print0 2>/dev/null |
  while IFS= read -r -d '' widget_file; do
    widget_name=${{widget_file##*/}}
    # Ignore filenames belonging to another numeric job or a dated archive.
    [[ ! "$widget_name" =~ [0-9]{{6,}} ]] || continue
    widget_mtime=$(stat -c %Y -- "$widget_file") || continue
    if test "$widget_mtime" -ge "$widget_since" && {{ test "$widget_until" -eq 0 || test "$widget_mtime" -le "$((widget_until+2))"; }}; then
      printf '%s\\0' "$widget_file"
    fi
  done;;
esac
fi
'''
    body += r'''} | sort -zu | while IFS= read -r -d '' widget_file; do
  widget_real=$(realpath -e -- "$widget_file" 2>/dev/null) || continue
  case "$widget_real" in "$root"/*) ;; *) continue;; esac
  test -f "$widget_real" || continue
  printf '%s\t%s\0' "$(stat -c %Y -- "$widget_real")" "$widget_real"
done | sort -zu | sort -zrn | {
widget_count=0
while IFS= read -r -d '' widget_entry; do
  widget_read_log "${widget_entry#*$'\t'}"
  widget_count=$((widget_count+1))
  if test "$widget_count" -ge 6; then break; fi
done
}
'''
    return body


def read_log_records(output: str) -> list[tuple[str, int, str]]:
    records = output.split("\0")
    return [(records[i], int(records[i+1]), records[i+2])
            for i in range(0, len(records)-2, 3) if records[i+1].isdigit()]
