#!/app/.venv/bin/python
"""etb: esgf-toolbox helper. What is in this image, what was run with it, and where each simulation stands.

\b
    etb versions [--json | --live]          versions of everything in the image (build manifest)
    etb run [--note TEXT] -- COMMAND ...     run a command and record it in the run log
    etb log [--last N] [--json]              show the run log
    etb copy SRC WORK [--only DIR] [--dry-run]   copy a simulation to the shared work directory (milestone copied)
    etb done SIMU MILESTONE                  record a workflow milestone: fixed, linked, published, src-removed
    etb reopen SIMU [--note TEXT]            start again from step 3 for a new version of a simulation
    etb restart SIMU --from 1|3 [--delete]   start again: from the copy (1) or from QA (3)
    etb abandon SIMU [--delete]              drop a simulation: hidden from etb todo, WORK and RUN removed
    etb todo [SIMU] [--later | --all]        each step of each simulation: done, running, dead, next

The run log is a JSON lines file (default ./etb-runs.jsonl, or --log / $ETB_LOG). Each run writes a
"start" record before the command and an "end" record after it, so a run killed by a job time limit
still leaves a trace. Every record carries the image build_id, which links it to the version manifest.
Workflow milestones go in the same file; share it ($ETB_LOG in the work directory) so the team sees them.
"""

from __future__ import annotations

import calendar
import functools
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Annotated

import typer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import versions  # noqa: E402  (toolbox/versions.py, next to this file)

app = typer.Typer(help=__doc__, no_args_is_help=True, add_completion=False, rich_markup_mode=None)

LogOption = Annotated[Path, typer.Option("--log", envvar="ETB_LOG", help="run log (JSON lines)")]
DEFAULT_LOG = Path("etb-runs.jsonl")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _user() -> str:
    # $USER is not reliable here: the image sets USER=root, whatever uid the container runs as, and a host
    # uid usually has no name inside the container. The tb wrapper passes the host login as ETB_USER.
    if os.environ.get("ETB_USER"):
        return os.environ["ETB_USER"]
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def _image() -> dict | None:
    if not versions.MANIFEST.is_file():
        return None
    manifest = json.loads(versions.MANIFEST.read_text())
    return {"build_id": manifest["build_id"], **manifest["build"]}


def _provider(command: str) -> dict | None:
    """The installed package that provides this console command, e.g. esgdrs -> esgprep 3.4.0."""
    for ep in entry_points(group="console_scripts", name=Path(command).name):
        if ep.dist is not None:
            return {"package": ep.dist.name, "version": ep.dist.version}
    return None


def _append(log: Path, record: dict) -> None:
    with log.open("a") as out:  # one write per record: lines from concurrent runs do not interleave
        out.write(json.dumps(record) + "\n")


HEARTBEAT_SECONDS = 60
# the QA tests, written out in the suggested esgqa commands: right even in a shell without etb-env.sh (whose
# $QA_TESTS is the same default; tb does not pass it into the image)
QA_TESTS = "-t wcrp_cmip7:1.0 -t cf:1.11"
ALIVE_WITHIN = 5 * 60  # a run with no "end" record and no heartbeat for this long is dead


def _alive_dir(log: Path) -> Path:
    return log.with_name(f".{log.name}.alive")


class _Heartbeat:
    """Touch .<log>.alive/<run_id> next to the log every minute while a run lasts, so etb todo can tell a
    running command from one killed without notice (SIGKILL at a job time limit). Best effort: a run goes
    on without it if the file cannot be written."""

    def __init__(self, log: Path, run_id: str):
        self.path = _alive_dir(log) / run_id
        self.stop = threading.Event()

    def __enter__(self):
        try:
            self.path.parent.mkdir(exist_ok=True)
            try:
                self.path.parent.chmod(0o2775)  # the team writes there too (only its creator can chmod)
            except OSError:
                pass
            self.path.touch()
        except OSError:
            return self
        threading.Thread(target=self._beat, daemon=True).start()
        return self

    def _beat(self):
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                os.utime(self.path)
            except OSError:
                return

    def __exit__(self, *exc):
        self.stop.set()
        self.path.unlink(missing_ok=True)


@functools.cache
def _rules_digest() -> str | None:
    """sha256 of the rules of this image's esgf-fix-tool (classify prints its start as "rules hash"); None without
    esgf-fix-tool. A plan carries the digest of the rules that wrote it (rules_digest)."""
    try:
        from esgf_fix_tool.cli.catalogues import default_rule_paths
        from esgf_fix_tool.ruleset import RuleSet
        return RuleSet.load(*default_rule_paths()).digest
    except Exception:  # noqa: BLE001  (no esgf-fix-tool, or rules that do not load: no digest, never a failed run)
        return None


def _read_plan(path: Path) -> dict:
    """{"plan": path, "rules": its rules_digest, "files": its number of files}; {} if it cannot be read."""
    try:
        data = json.loads(path.read_text())
        return {"plan": str(path.resolve()), "rules": data.get("rules_digest") or None, "files": len(data["files"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _facts(argv: list[str], cwd: str, run_id: str, exit_code: int = 0) -> dict:
    """What a finished run of the QA -> fix loop established, saved in its end record, so etb todo reads it from the
    log instead of files that may change since: the rules of a classify, the plan written (its rules, its files),
    what an apply or its dry run did file by file. {} for other commands, or when nothing can be read."""
    try:
        kind = run_kind(argv, None)
        if not kind:
            return {}
        if kind[0] in ("classify", "final-classify"):
            return {"rules": _rules_digest()}
        if kind[0] in ("plan", "final-plan") and exit_code == 0 and (out := _output(argv)):  # failed: the file is an older one
            return _read_plan(Path(cwd) / out)
        if kind[0] == "apply" and len(argv) > 2:
            counts, reasons = _run_summary([{"run_id": run_id, "argv": argv, "cwd": cwd}])
            return {**_read_plan(Path(cwd) / argv[2]), "summary": counts, "reasons": reasons}
    except Exception:  # noqa: BLE001  (best effort: the run itself is recorded anyway)
        return {}
    return {}


def _start_record(log: Path, argv: list[str], note: str | None = None, **extra) -> dict:
    base = {"run_id": uuid.uuid4().hex[:12], "time": _now()}
    _append(log, {**base, "event": "start", "argv": argv, "cwd": os.getcwd(), "user": _user(),
                  "uid": os.getuid(), "host": socket.gethostname(), "image": _image(),
                  "provider": _provider(argv[0]), "note": note, **extra})
    return base


def _end_record(log: Path, base: dict, status: str, exit_code: int, started: float, **extra) -> None:
    _append(log, {**base, "time": _now(), "event": "end", "status": status, "exit_code": exit_code,
                  "duration_seconds": round(time.monotonic() - started, 3), **extra})


@contextmanager
def _recorded(log: Path, argv: list[str], **extra):
    """Record an etb subcommand as a run (start, heartbeat, end), like etb run does for other commands."""
    started = time.monotonic()
    try:
        base = _start_record(log, argv, **extra)
    except OSError as exc:
        typer.echo(f"etb: cannot write the run log {log}: {exc} (use --log PATH)", err=True)
        raise typer.Exit(2) from None
    status, code = "nonzero", 1
    try:
        with _Heartbeat(log, base["run_id"]):
            yield base
        status, code = "ok", 0
    except typer.Exit as exc:
        code = exc.exit_code
        status = "ok" if code == 0 else "nonzero"
        raise
    except KeyboardInterrupt:
        status, code = "killed", 130
        raise
    finally:
        _end_record(log, base, status, code, started)


@app.command("versions")
def versions_command(
    as_json: Annotated[bool, typer.Option("--json", help="print the full manifest as JSON")] = False,
    live: Annotated[bool, typer.Option("--live", help="compare with what is installed now (exit 1 on drift)")] = False,
):
    """Versions of everything in the image, recorded when it was built."""
    raise typer.Exit(versions.main(["--json"] if as_json else ["--live"] if live else []))


@app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def run_command(
    command: Annotated[list[str], typer.Argument(help="the command to run, after --")],
    log: LogOption = DEFAULT_LOG,
    note: Annotated[str | None, typer.Option(help="free text saved with the run")] = None,
):
    """Run a command and record it in the run log. Exits with the command's exit code."""
    start = time.monotonic()
    try:
        base = _start_record(log, command, note)
    except OSError as exc:
        typer.echo(f"etb: cannot write the run log {log}: {exc}. Nothing was run (use --log PATH).", err=True)
        raise typer.Exit(2) from None

    env = {**os.environ, "ETB_RUN_ID": base["run_id"]}
    try:
        child = subprocess.Popen(command, env=env)
    except OSError as exc:
        _end_record(log, base, "not_started", 127, start, error=str(exc))
        typer.echo(f"etb: cannot run {command[0]}: {exc}", err=True)
        raise typer.Exit(127) from None

    # A cancelled job (SIGTERM) or Ctrl-C must still get its "end" record. Ctrl-C already reaches the
    # command through the terminal's process group, so only SIGTERM is forwarded.
    def forward(signum, _frame):
        child.send_signal(signum)
    previous = {signal.SIGTERM: signal.signal(signal.SIGTERM, forward),
                signal.SIGINT: signal.signal(signal.SIGINT, signal.SIG_IGN)}
    try:
        with _Heartbeat(log, base["run_id"]):
            returncode = child.wait()
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)

    exit_code = returncode if returncode >= 0 else 128 - returncode  # killed by signal N -> 128 + N
    # "nonzero", not "failed": some tools exit non-zero by design (esgf-fix-tool classify: 10, 20, ...).
    status = "ok" if returncode == 0 else "killed" if returncode < 0 else "nonzero"
    facts = _facts(command, os.getcwd(), base["run_id"], exit_code)
    _end_record(log, base, status, exit_code, start, **({"facts": facts} if facts else {}))
    raise typer.Exit(exit_code)


@app.command("rules-digest")
def rules_digest_command():
    """The sha256 of this image's esgf-fix-tool rules (a plan's rules_digest when these rules wrote it)."""
    digest = _rules_digest()
    if not digest:
        typer.echo("etb: no esgf-fix-tool rules in this environment", err=True)
        raise typer.Exit(1)
    typer.echo(digest)


def _simu_name(value: str | None) -> str | None:
    """A simulation name as etb copy records it (the name of WORK): tab completion's trailing / removed."""
    return value.rstrip("/") if value else value


def read_runs(log: Path) -> list[dict]:
    """Merge start/end records into one dict per run, oldest first. A run without "end" is still running
    or was killed without notice (e.g. SIGKILL at a job time limit)."""
    runs: dict[str, dict] = {}
    for line in log.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("event") not in ("start", "end"):  # workflow milestones share the file
            continue
        run = runs.setdefault(record["run_id"], {"status": "no_end_record"})
        if record.pop("event") == "start":
            record["start"] = record.pop("time")
        else:
            record["end"] = record.pop("time")
        run.update(record)
    return list(runs.values())


@app.command("log")
def log_command(
    log: LogOption = DEFAULT_LOG,
    last: Annotated[int, typer.Option(help="number of runs to show")] = 20,
    as_json: Annotated[bool, typer.Option("--json", help="one merged JSON object per run")] = False,
):
    """Show the run log, most recent last."""
    if not log.is_file():
        typer.echo(f"etb: no run log at {log}", err=True)
        raise typer.Exit(1)
    runs = read_runs(log)[-last:]
    if as_json:
        for run in runs:
            typer.echo(json.dumps(run))
        return
    for run in runs:
        image = (run.get("image") or {}).get("build_id", "-")
        duration = run.get("duration_seconds")
        took = f"{duration:.0f}s" if duration is not None else "-"
        exit_code = run.get("exit_code", "-")
        typer.echo(f"{run['run_id']}  {run.get('start', '-')}  {run['status']:13} exit {exit_code!s:3} "
                   f"{took:>6}  build {image}  {' '.join(run.get('argv', []))[:80]}")


# ---------------------------------------------------------------- workflow: copy, done, todo

# Milestones in workflow order, with the next action an operator takes after each one.
MILESTONES = {
    "copied": "deduplicate ATM/SRF, then QA -> fix loop until classify exits 0 (steps 2-5)",
    "fixed": "esgdrs make upgrade --link into the DRS (step 6)",
    "linked": "final QA gate, mapfiles, pre-test publication, publication (steps 7-10)",
    "published": "wait for the delay, then rm -r the source (step 11)",
    "src-removed": "nothing: done",
}


def _milestone(log: Path, simu: str, milestone: str, **details) -> dict:
    record = {"event": "milestone", "time": _now(), "simu": simu, "milestone": milestone, "user": _user(),
              "uid": os.getuid(), "host": socket.gethostname(), "image": _image(), **details}
    _append(log, record)
    return record


def read_milestones(log: Path) -> dict[str, list[dict]]:
    """Milestone records per simulation, oldest first."""
    found: dict[str, list[dict]] = {}
    if log.is_file():
        for line in log.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                if record.get("event") == "milestone":
                    found.setdefault(record["simu"], []).append(record)
    return found


# Jobs submitted on TGCC: etb_msub (tgcc/etb-env.sh) writes one line per job in
# <dir of the shared log>/_runs/SIMU/submitted.jsonl ({"time", "job_id", "name", "simu"}), WORK known or not (the
# copy job comes before the copied milestone); nothing reaches the run log before the job starts. In the job,
# etb-env.sh adds {"event": "started", "job_id", ...} and, at its end, {"event": "ended", "exit_code", ...}: a job
# that stops before recording anything (no SRC, ...) or still in its first part (dsync before its check) is seen.
SUBMITTED = "submitted.jsonl"
JOB_STEP = (("dsync", 1), ("qafinal", 7), ("qa", 3), ("apply", 4), ("repack", 5), ("mapfile", 8),
            ("stac", 9))  # -r name
QUEUED_DAYS = 2  # an older submission with no run since: cancelled or lost, forgotten


def _queued(rd: str, starts: list[str], now: datetime) -> dict[int, list[dict]]:
    """step -> the jobs submitted for it after the simulation's latest recorded run, each with its "started" and
    "ended" records if the job wrote them."""
    try:
        lines = (Path(rd) / SUBMITTED).read_text().splitlines()
    except OSError:
        return {}
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    events = {}  # job_id -> {"started": record, "ended": record}
    for record in records:
        if isinstance(record, dict) and record.get("event") in ("started", "ended"):
            events.setdefault(str(record.get("job_id")), {})[record["event"]] = record
    latest, out = max(starts, default=""), {}
    for job in records:
        if not isinstance(job, dict) or "event" in job:
            continue
        try:
            age = now - datetime.fromisoformat(job["time"])
        except (ValueError, KeyError, TypeError):
            continue
        step = next((s for prefix, s in JOB_STEP if str(job.get("name", "")).startswith(prefix)), None)
        if step and job["time"] > latest and age.days < QUEUED_DAYS:
            out.setdefault(step, []).append({**job, **events.get(str(job.get("job_id")), {})})
    return out


def _today() -> date:
    return datetime.now(UTC).date()


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))



class _Progress:
    """Copy progress on stderr: rewritten in place on a terminal, one line every 30 s otherwise (job logs)."""

    def __init__(self, files: int, total: int):
        self.files, self.total = files, total
        self.done_files = self.done = 0
        self.start = self.shown = time.monotonic()
        self.tty = sys.stderr.isatty()
        self.every = 1 if self.tty else 30
        self.current = ""

    def add(self, n: int, current: str) -> None:
        self.done += n
        self.current = current
        if time.monotonic() - self.shown >= self.every:
            self.show()

    def file_done(self) -> None:
        self.done_files += 1

    def show(self, end: str = "") -> None:
        self.shown = now = time.monotonic()
        rate = self.done / max(now - self.start, 1e-9)
        left = (self.total - self.done) / rate if rate else 0
        pct = 100 * self.done / self.total if self.total else 100
        line = (f"{pct:5.1f}%  {self.done / 1e9:.1f}/{self.total / 1e9:.1f} GB  "
                f"{self.done_files}/{self.files} files  {rate / 1e6:.0f} MB/s  "
                f"ETA {int(left // 3600)}h{int(left % 3600 // 60):02d}  {self.current}")
        if self.tty:
            width = shutil.get_terminal_size().columns - 1
            sys.stderr.write("\r" + line[:width].ljust(width) + end)
        else:
            sys.stderr.write(line + "\n")
        sys.stderr.flush()

    def close(self) -> None:
        if self.files:
            self.current = ""
            self.show(end="\n")


def _copy_file(src: Path, dst: Path, progress: _Progress, label: str, chunk: int = 16 << 20) -> None:
    """shutil.copy2, in chunks so the progress line moves during a large file."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while block := fin.read(chunk):
            fout.write(block)
            progress.add(len(block), label)
    shutil.copystat(src, dst)


@app.command("copy")
def copy_command(
    src: Annotated[Path, typer.Argument(help="the simulation output directory (source, left untouched)")],
    work: Annotated[Path, typer.Argument(help="the copy in the shared work directory, e.g. .../work/$SIMU")],
    log: LogOption = DEFAULT_LOG,
    simu: Annotated[str | None, typer.Option(help="simulation name; default: the name of WORK", callback=_simu_name)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="show what would be copied, copy nothing")] = False,
    only: Annotated[list[str] | None, typer.Option(
        "--only", help="copy only this sub-folder of SRC, e.g. CMIP7 (not MONITORING); may be repeated")] = None,
):
    """Copy SRC to WORK and record the milestone 'copied'. Safe to run again: files already copied are kept.
    With --only CMIP7, only SRC/CMIP7 is copied, to WORK/CMIP7.

    Each file is written under a temporary name and renamed when complete, so an interrupted copy never
    leaves a truncated file under its real name. A file already in WORK with the same size is kept; one with
    a different size is reported and left alone (exit 1)."""
    src, work = src.resolve(), work.resolve()
    simu = simu or work.name
    if not src.is_dir():
        typer.echo(f"etb: {src} is not a directory", err=True)
        raise typer.Exit(2)
    if work.is_relative_to(src) or src.is_relative_to(work):
        typer.echo("etb: SRC and WORK must not contain each other", err=True)
        raise typer.Exit(2)
    only = sorted(set(only or []))
    bad = [part for part in only if Path(part).name != part or part in ("", ".", "..") or not (src / part).is_dir()]
    if bad:
        typer.echo(f"etb: --only {bad[0]}: not a sub-folder of {src}", err=True)
        raise typer.Exit(2)
    previous = [m for m in read_milestones(log).get(simu, []) if m["milestone"] == "copied"]
    if previous:
        typer.echo(f"etb: {simu} was already copied on {previous[-1]['time']} by {previous[-1]['user']} "
                   f"({previous[-1]['files']} files); checking for missing files.")

    if dry_run:
        _copy_tree(src, work, simu, log, only, dry_run=True)
        return
    argv = ["etb", "copy", str(src), str(work), *(a for part in only for a in ("--only", part))]
    with _recorded(log, argv, simu=simu):
        _copy_tree(src, work, simu, log, only, dry_run=False)


def _copy_tree(src: Path, work: Path, simu: str, log: Path, only: list[str], *, dry_run: bool) -> None:
    # first list everything, so the progress line knows the total; then copy
    if not dry_run:
        typer.echo(f"{simu}: listing {src}{' (' + ', '.join(only) + ' only)' if only else ''} ...", err=True)
    kept = 0
    total_bytes = 0
    mismatched, skipped_links, dirs, to_copy = [], [], [], []
    tops = [src / part for part in only] if only else [src]
    for path in sorted(p for top in tops for p in ([top] if only else []) + list(top.rglob("*"))):
        rel = path.relative_to(src)
        if path.is_symlink():
            skipped_links.append(str(rel))
        elif path.is_dir():
            dirs.append(rel)
        else:
            size = path.stat().st_size
            total_bytes += size
            target = work / rel
            if not target.exists():
                to_copy.append((rel, size))
            elif target.stat().st_size == size:
                kept += 1
            else:
                mismatched.append(str(rel))
    copied = len(to_copy)
    if not dry_run:
        typer.echo(f"{simu}: {copied} file(s) to copy, {sum(s for _, s in to_copy) / 1e9:.2f} GB", err=True)
        for rel in dirs:
            (work / rel).mkdir(parents=True, exist_ok=True)
        progress = _Progress(len(to_copy), sum(s for _, s in to_copy))
        for rel, _size in to_copy:
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f".{target.name}.etb-partial")
            _copy_file(src / rel, partial, progress, str(rel))
            os.replace(partial, target)
            progress.file_done()
        progress.close()

    files = copied + kept + len(mismatched)
    verb = "would copy" if dry_run else "copied"
    typer.echo(f"{simu}: {verb} {copied} file(s), {kept} already there, {len(mismatched)} different, "
               f"{len(skipped_links)} symlink(s) skipped; {files} files, {total_bytes / 1e9:.2f} GB in SRC{'/' + ','.join(only) if only else ''}")
    for rel in mismatched[:20]:
        typer.echo(f"  different size in WORK, left alone: {rel}", err=True)
    for rel in skipped_links[:20]:
        typer.echo(f"  symlink not copied: {rel}", err=True)
    if dry_run:
        return
    if mismatched:
        typer.echo("etb: milestone 'copied' not recorded: fix the files above, then run etb copy again", err=True)
        raise typer.Exit(1)
    _milestone(log, simu, "copied", src=str(src), work=str(work), files=files, bytes=total_bytes,
               symlinks_skipped=len(skipped_links), only=only or None)


@app.command("done")
def done_command(
    simu: Annotated[str, typer.Argument(help="simulation name, as used by etb copy", callback=_simu_name)],
    milestone: Annotated[str, typer.Argument(help="fixed, linked, published or src-removed")],
    log: LogOption = DEFAULT_LOG,
    note: Annotated[str | None, typer.Option(help="free text saved with the milestone")] = None,
):
    """Record that a simulation reached a workflow milestone."""
    order = list(MILESTONES)
    if milestone not in order or milestone == "copied":
        typer.echo(f"etb: unknown milestone {milestone!r}; use one of: {', '.join(order[1:])} "
                   "(copied is recorded by etb copy)", err=True)
        raise typer.Exit(2)
    reached = {m["milestone"] for m in read_milestones(log).get(simu, [])}
    missing = [m for m in order[:order.index(milestone)] if m not in reached]
    if missing:
        typer.echo(f"etb: warning: {simu} has no {', '.join(missing)} milestone yet", err=True)
    _milestone(log, simu, milestone, note=note)
    typer.echo(f"{simu}: {milestone}")


# The command a milestone should be backed by in the run log, run between the previous milestone and it.
# (copied is recorded by etb copy itself; src-removed happens outside the image.)
EVIDENCE = {
    "fixed": ("esgf-fix-tool apply", lambda argv: Path(argv[0]).name == "esgf-fix-tool" and argv[1:2] == ["apply"]
              and "--dry-run" not in argv, True),
    "linked": ("esgdrs make upgrade --link", lambda argv: Path(argv[0]).name == "esgdrs"
               and argv[1:3] == ["make", "upgrade"] and "--link" in argv, True),
    "published": ("esgmapfile make", lambda argv: _is_mapfile(argv), False),
}


def _layout_warnings(work: str | None) -> list[str]:
    """WORK keeps the source's layout, one folder per model component: WORK/CMIP7/<realm>/*.nc (ATM, OCE, SRF...).
    The rules limited to a realm, and the final QA (the realm of a DRS file comes from its WORK folder), need it:
    files directly in WORK/CMIP7/ are said, before they reach the DRS."""
    base = Path(work) / "CMIP7" if work else None
    try:
        flat = sum(1 for entry in os.scandir(base) if entry.is_file() and entry.name.endswith(".nc")) if base else 0
    except OSError:  # WORK not there (removed, another machine): nothing to say
        return []
    if not flat:
        return []
    return [f"{flat} file{'s' if flat > 1 else ''} directly in {base}/, not in a realm folder (ATM, OCE, SRF...): "
            "the rules limited to a realm do not apply to them; put them back in their folder (mv keeps the DRS links)"]


def _drs_dirs(work: str | None, root: str) -> list[str] | None:
    """This simulation's directories in the DRS: <root>/MIP-DRS7/CMIP7/<activity>/<institution>/<source>/<experiment>/
    <variant>, from the facets of one WORK file name (as etb-env.sh finds DRS_SIMU); None if WORK cannot tell."""
    if not work or not Path(work).is_dir():
        return None
    facets = next((f for f in (p.stem.split("_") for p in Path(work).rglob("*.nc")) if len(f) >= 8), None)
    if not facets:  # no file in the DRS syntax
        return None
    return sorted(str(p) for p in Path(root).glob(f"MIP-DRS7/CMIP7/*/*/{facets[5]}/{facets[6]}/{facets[7]}")
                  if p.is_dir())


def _undo_commands(reset: dict | None, found: list, work: str | None, w: str, rd: str, simu: str) -> list[str]:
    """After restart --from 5-8: what the later steps left on disk, to undo before doing them again, as long as
    each step was not redone since: the DRS of this simulation (only if every DRS file still has its WORK link:
    a file with a single link would be the only copy of its data), the final QA report, the mapfiles."""
    if not reset or reset["milestone"] != "restarted" or _reset_step(reset) < 5:
        return []
    n, t = _reset_step(reset), reset["time"]
    before = [(k, r) for k, r, start in found if start < t]
    after = {k for k, _, start in found if start >= t}
    undo, day = [], t[:10].replace("-", "")
    upgrades = [r for k, r in before if k == "drs"]
    if n <= 6 and "drs" not in after and upgrades:
        argv = upgrades[-1]["argv"]
        root = argv[argv.index("--root") + 1] if "--root" in argv[:-1] else "$DRS_ROOT"
        found_dirs = _drs_dirs(work, root)
        dirs = "$DRS_SIMU" if found_dirs is None else " ".join(found_dirs)  # WORK cannot tell: etb-env.sh's
        if dirs:  # nothing in the DRS any more: already undone
            undo.append(f'test -z "$(find {dirs} -type f -links 1 | head -1)" && rm -rf {dirs}   '
                        "# the DRS of this simulation (refused if a file there has lost its WORK link)")
    if n <= 7 and "final-qa" not in after and Path(f"{rd}/qa_final").is_dir():
        undo.append(f"mv {rd}/qa_final {rd}/qa_final.before-{day}   # the old final QA, set aside")
    mapfile_runs = [r for k, r in before if k == "mapfile"]
    if n <= 8 and "mapfile" not in after and mapfile_runs:
        for d in mapfile_dirs(mapfile_runs[-1]["argv"]):
            if any(Path(d).glob("*.map")):
                undo.append(f"mv {d} {d}.before-{day}   # the old mapfiles, set aside")
    return undo


def _reset_step(record: dict) -> int:
    """The first step a reset milestone starts again: restarted --from N, reopened 3 (QA)."""
    return int(record.get("from_step") or 3) if record["milestone"] == "restarted" else 3


def missing_evidence(records: list[dict], runs: list[dict], window=lambda milestone: "") -> list[str]:
    """Milestones with no matching successful command in the log, e.g. 'linked' but no esgdrs --link run.
    A command counts when it ran between the previous milestone and this one, and after the latest reset reaching
    the milestone's step (window(milestone): restart --from 7 does not reset 'fixed' nor 'linked'); apply and esgdrs
    must also name the simulation's WORK directory (known from etb copy). esgmapfile works on the DRS, so for
    'published' only the time window applies."""
    order = list(MILESTONES)
    by_name = {}
    for r in sorted(records, key=lambda r: r["time"]):
        by_name.setdefault(r["milestone"], r)  # first time each milestone was reached
    work = by_name.get("copied", {}).get("work")
    warnings = []
    for milestone, (what, matches, needs_work) in EVIDENCE.items():
        if milestone not in by_name:
            continue
        reached = by_name[milestone]["time"]
        earlier = [by_name[m]["time"] for m in order[:order.index(milestone)] if m in by_name]
        since = max([*earlier, window(milestone)])
        found = any(
            matches(run["argv"])
            and run.get("exit_code") == 0 and since <= run.get("start", "") <= reached
            and (not needs_work or not work or any(work in a for a in run["argv"]))
            for run in runs if run.get("argv")
        )
        if not found:
            where = f" on {work}" if needs_work and work else ""
            warnings.append(f"{milestone} without a successful {what}{where} in the log")
    return warnings


# ---------------------------------------------------------------- etb todo: each step of each simulation
# The steps come from the milestones and from the commands in the run log (recorded by tb / etb run).
# Previews (--dry-run, esgdrs make tree, cmip7repack -x) never make a step done; they only move the
# suggested command on to the real one. Each step carries the command to run next, ready to copy-paste.

STEPS = ["copy", "deduplicate", "QA", "fix", "repack", "DRS", "final QA", "mapfiles", "pre-test publication",
         "publication", "rm SRC"]
MILESTONE_STEP = {"copied": 1, "fixed": 5, "linked": 6, "published": 10, "src-removed": 11}
PERMANENT = ("copied", "src-removed")  # done once per simulation, kept by etb reopen
SYMBOL = {"done": "✓", "next": "▶", "running": "⧗", "dead": "†", "failed": "✗", "skipped": "–",
          "waiting": "…", "todo": "·"}
DECISIONS = {0: "clean", 10: "known", 20: "new_rule: rule or review needed, PR on esgf-fix-tool",
             21: "blocked_upstream: tell the simulation team", 30: "no_change: same fixable findings, tool bug",
             40: "checker_error: the checker crashed on some files (classify --show 30 says which)"}
def _under(arg: str, path: str) -> bool:
    return arg == path or arg.startswith(path.rstrip("/") + "/")


def _names(run: dict, simu: str, work: str | None) -> bool:
    """Whether a recorded command is about this simulation: it names WORK, or a path with the simulation
    name as a whole component (e.g. $RUN/qa_1/... = .../_runs/SIMU/qa_1/...)."""
    if run.get("simu") == simu:
        return True
    for arg in run["argv"][1:]:
        for piece in arg.replace("=", " ").split():
            if (work and _under(piece, work)) or simu in Path(piece).parts:
                return True
    return False


# Step 8: the mapfiles go into the DRS, in a hidden folder of each variant folder of the simulation ($DRS_SIMU):
# <variant>/.mapfiles/<dataset id>.v<version>.map. esgmapfile has one --outdir, so this loop runs it on each variant
# folder, as one recorded command (one exit code for them all). Its log goes to RUN (--log): the recorded command
# names the simulation's RUN folder, so etb todo knows whose it is (the DRS paths do not name the simulation).
# esgmapfile skips dot folders when it scans (--ignore-dir), so .mapfiles is never taken for data.
MAPFILES = ".mapfiles"
MAPFILE_LOOP = ('p=$1; log=$2; n=$3; shift 3; rc=0; for d; do esgmapfile make -p "$p" --directory "$d" '
                f'--outdir "$d/{MAPFILES}" --log "$log" --max-processes "$n" || rc=1; done; exit $rc')


def mapfile_loop_command(project: str, log_dir: str, processes: str, dirs: str) -> str:
    """The step-8 command: sh -c MAPFILE_LOOP _ PROJECT LOG_DIR PROCESSES VARIANT_DIR..."""
    return f"tb sh -c '{MAPFILE_LOOP}' _ {project} {log_dir} {processes} {dirs}"


def _mapfile_loop(argv: list[str]) -> bool:
    return Path(argv[0]).name in ("sh", "bash") and argv[1:2] == ["-c"] and "esgmapfile make" in " ".join(argv[2:3])


def _is_mapfile(argv: list[str]) -> bool:
    return (Path(argv[0]).name == "esgmapfile" and argv[1:2] == ["make"]) or _mapfile_loop(argv)


def mapfile_dirs(argv: list[str]) -> list[str]:
    """Where a mapfile run wrote its mapfiles: <variant>/.mapfiles for each variant folder of the step-8 loop, or
    the --outdir of a plain esgmapfile make (the flat WORK/Mapfiles of before)."""
    if _mapfile_loop(argv):
        return [f"{d.rstrip('/')}/{MAPFILES}" for d in argv[7:]] if argv[3:4] == ["_"] else []
    if "--outdir" in argv[:-1]:
        return [argv[argv.index("--outdir") + 1]]
    return []


def run_kind(argv: list[str], work: str | None) -> tuple[str, bool] | None:
    """What a recorded command is in the workflow, and whether it is only a preview."""
    name, sub = Path(argv[0]).name, argv[1] if len(argv) > 1 else ""
    if name == "etb" and sub == "copy":
        return "copy", "--dry-run" in argv
    if name == "esgf-fix-tool" and sub == "classify":
        return ("final-classify" if "--final" in argv else "classify"), False
    if name == "esgf-fix-tool" and sub == "plan" and "--final" in argv:
        return "final-plan", False  # from the final report: fixes in the DRS, not the QA loop
    if name == "esgf-fix-tool" and sub == "apply" and work and "--only-under" in argv[:-1] \
            and not _under(argv[argv.index("--only-under") + 1], work):
        return "final-fix", "--dry-run" in argv  # files of the DRS (apply --break-hardlinks), not WORK
    if name == "esgf-fix-tool" and sub in ("deduplicate", "plan", "apply"):
        return sub, "--dry-run" in argv
    if name == "esgqa":  # on WORK: the QA loop; elsewhere (the DRS): the final gate
        return ("qa" if not work or any(_under(a, work) for a in argv[1:]) else "final-qa"), False
    if name == "esgdrs" and argv[1:3] in (["make", "upgrade"], ["make", "tree"]):
        return "drs", argv[2] == "tree"
    if _is_mapfile(argv):
        return "mapfile", False
    if name == "map2stac":
        return "stac", False
    if any("check_cmip7_packing" in a for a in argv):  # repack-job.sh CHECK=1, or the check without a job
        return "repack-check", False
    if any("cmip7repack" in a for a in argv):  # usually inside sh -c 'find ... | xargs cmip7repack -o'
        tokens = " ".join(argv).replace("'", " ").replace('"', " ").split()
        return "repack", "-o" not in tokens
    return None


def run_state(run: dict, log: Path) -> str:
    """ok, failed (non-zero exit), running (no end record, recent heartbeat) or dead."""
    status = run.get("status")
    if status == "ok":
        return "ok"
    if status == "no_end_record":
        try:
            beat = (_alive_dir(log) / run["run_id"]).stat().st_mtime
        except OSError:
            return "dead"
        return "running" if time.time() - beat < ALIVE_WITHIN else "dead"
    return "dead" if status == "killed" else "failed"


def _job(name: str, simu: str) -> str | None:
    """A site's job command for a heavy step, from $ETB_JOB_QA / $ETB_JOB_COPY / ... ({simu} is replaced), or None.
    E.g. ETB_JOB_QA='SIMU={simu} ccc_msub -r qa-{simu} /path/qa-job.sh' (set by a site's environment script)."""
    template = os.environ.get(f"ETB_JOB_{name}", "").strip()
    return template.replace("{simu}", simu) if template else None


def _duration(seconds: float) -> str:
    if seconds < 60:
        return "<1 min"
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min"


def _apply_progress(run: dict, running: bool = False) -> str:
    """'n/total files (p%), f failed, ~t left' for an apply run: its plan, and its own lines in its fixlog
    (etb_run_id), so a resubmitted run does not count what an earlier one did. '' if unknown."""
    argv, cwd = run["argv"], Path(run.get("cwd") or ".")
    try:
        fixlog = argv[argv.index("--fixlog") + 1] if "--fixlog" in argv[:-1] else "fixlog.jsonl"
        total = len(json.loads((cwd / argv[2]).read_text())["files"])
        mine = [r for r in (json.loads(line) for line in (cwd / fixlog).read_text().splitlines()
                            if run["run_id"] in line) if r.get("etb_run_id") == run["run_id"]]
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        return ""
    done, failed = len(mine), sum(r.get("status") == "failed" for r in mine)
    text = f"{done}/{total} files ({100 * done / total:.0f}%)" if total else f"{done} files"
    text += f", {failed} failed" if failed else ""
    if running and 0 < done < total:
        spent = (datetime.now(UTC) - datetime.fromisoformat(run["start"])).total_seconds()
        text += f", ~{_duration(spent / done * (total - done))} left"
    return text


def _mapfile_files(variants: list[str], version: str | None) -> int:
    """The files a mapfile run makes a line for: the *.nc of the latest version of each dataset under these variant
    folders (or of VERSION when the run was given one). Dot folders and files/ are what esgmapfile skips too."""
    total = 0
    for variant in variants:
        for top, dirs, _ in os.walk(variant):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "files"]
            versions = sorted(d for d in dirs if re.fullmatch(r"v\d+", d))
            if versions:
                pick = f"v{version}" if version else versions[-1]
                try:
                    total += sum(n.endswith(".nc") for n in os.listdir(os.path.join(top, pick))) if pick in versions else 0
                except OSError:
                    pass
                dirs[:] = [d for d in dirs if d not in versions]
    return total


def _mapfile_progress(run: dict) -> str:
    """'n/total files (p%), f failed, ~t left' for a running step-8 loop: one line per file in the esgmapfile logs it
    writes to RUN (--log), against the files of its variant folders. '' if unknown (a plain esgmapfile make)."""
    argv = run["argv"]
    if not _mapfile_loop(argv) or argv[3:4] != ["_"] or len(argv) < 8:
        return ""
    version = re.search(r"--version (\d+)", argv[2])
    total = _mapfile_files(argv[7:], version and version.group(1))
    try:
        started = datetime.fromisoformat(run["start"]).timestamp()
    except (KeyError, ValueError):
        return ""
    done = failed = 0
    for log in Path(argv[5]).glob("esgmapfile-*.log"):
        try:
            if log.stat().st_mtime < started:  # an earlier run's
                continue
            with log.open(errors="replace") as lines:
                for line in lines:  # esgprep pads the level to 7 characters: ":: SUCCESS ::", ":: ERROR   ::"
                    level = re.match(r":: (SUCCESS|ERROR) *::", line)
                    if level:
                        done += 1
                        failed += level.group(1) == "ERROR"
        except OSError:
            continue
    if not total and not done:
        return ""
    text = f"{done}/{total} files ({100 * done / total:.0f}%)" if total else f"{done} files"
    text += f", {failed} failed" if failed else ""
    if 0 < done < total:
        spent = datetime.now(UTC).timestamp() - started
        text += f", ~{_duration(spent / done * (total - done))} left"
    elif not done:
        text += ", starting (loading the vocabularies)"
    return text


def _shard(argv: list[str]) -> tuple[int, int] | None:
    """(k, K) of an apply run with --shard k/K, else None."""
    value = argv[argv.index("--shard") + 1] if "--shard" in argv[:-1] else next(
        (a.split("=", 1)[1] for a in argv if a.startswith("--shard=")), None)
    m = re.fullmatch(r"(\d+)/(\d+)", value or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _repack_shard(argv: list[str]) -> tuple[int, int] | None:
    """(k, K) of a repack-job.sh shard: its file list is $RUN/repack[-x|-check].list.shard-<k>of<K>; else None."""
    m = re.search(r"repack(?:-x|-check)?\.list\.shard-(\d+)of(\d+)", " ".join(argv))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _repack_progress(runs: list[dict], running: list[dict]) -> str:
    """'n/total files, p% of the data, ~t left' over the latest run of each repack shard (or the whole run): each
    run's file list ($RUN/repack[-x][-again].list[.shard-kofK], in its command) and the files repack-job.sh records
    as done next to it (.done). The data, not the number of files: the biggest files go first. Time left: the
    slowest shard still running. '' if unknown (no list in the command, e.g. a run without repack-job.sh)."""
    files = done = 0
    data = data_done = 0.0
    left = []
    for run in runs:
        listed = next((a for a in run["argv"] if re.search(r"/repack(?:-x)?(?:-again)?\.list(?:\.shard-\d+of\d+)?$", a)),
                      None)
        if not listed:
            continue
        try:
            names = [n for n in Path(listed).read_text().splitlines() if n]
            finished = set(Path(listed.replace(".list", ".done", 1)).read_text().splitlines())
        except OSError:
            continue

        def size(name):
            try:
                return os.stat(name).st_size
            except OSError:
                return 0
        sizes = {n: size(n) for n in names}
        mine, mine_done = sum(sizes.values()), sum(sizes[n] for n in names if n in finished)
        files, done = files + len(names), done + sum(n in finished for n in names)
        data, data_done = data + mine, data_done + mine_done
        if run in running and mine_done:
            spent = (datetime.now(UTC) - datetime.fromisoformat(run["start"])).total_seconds()
            if spent > 0 and mine > mine_done:
                left.append((mine - mine_done) / (mine_done / spent))
    if not files:
        return ""
    text = f"{done}/{files} files" + (f", {100 * data_done / data:.0f}% of the data" if data else "")
    return text + (f", ~{_duration(max(left))} left" if left else "")


def _plan_path(run: dict) -> str:
    return str(Path(run.get("cwd") or ".") / run["argv"][2]) if len(run["argv"]) > 2 else ""


def _plan_size(path: str | None) -> int | None:
    """The number of files of a fix plan, None if it cannot be read."""
    try:
        return len(json.loads(Path(path).read_text())["files"]) if path else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _plan_progress(runs: list[dict], running: list[dict]) -> str:
    """'n/total files (p%), f failed, ~t left' over every apply run of one plan (shards, resumes): each run's
    own lines in its fixlog (etb_run_id), the latest record of a file winning. '' if unknown."""
    latest = {}
    try:
        total = len(json.loads(Path(_plan_path(runs[-1])).read_text())["files"])
        for run in runs:
            argv, cwd = run["argv"], Path(run.get("cwd") or ".")
            fixlog = cwd / (argv[argv.index("--fixlog") + 1] if "--fixlog" in argv[:-1] else "fixlog.jsonl")
            if not fixlog.is_file():
                continue
            for line in fixlog.read_text().splitlines():
                if run["run_id"] in line:
                    record = json.loads(line)
                    if record.get("etb_run_id") == run["run_id"]:
                        latest[record["file"]] = record.get("status")
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        return ""
    done, failed = len(latest), sum(status == "failed" for status in latest.values())
    text = f"{done}/{total} files ({100 * done / total:.0f}%)" if total else f"{done} files"
    text += f", {failed} failed" if failed else ""
    rate = 0.0  # files per second of the runs still going on
    for run in running:
        spent = (datetime.now(UTC) - datetime.fromisoformat(run["start"])).total_seconds()
        mine = sum(1 for line in _fixlog_lines(run) if line.get("etb_run_id") == run["run_id"])
        rate += mine / spent if spent > 0 else 0
    if rate and done < total:
        text += f", ~{_duration((total - done) / rate)} left"
    return text


def _run_summary(runs: list[dict]) -> tuple[dict, str]:
    """What an apply or its dry run (shards, resumes) did per file of the plan, the latest record of a file winning:
    {"change": n, "nothing": n, "refused": n} and the main reasons for refusing ('45 Unreviewed climatological time
    semantics · 14 ...'), from each run's own fixlog lines."""
    latest = {}
    for run in runs:
        for record in _fixlog_lines(run):
            if record.get("etb_run_id") == run["run_id"] and "file" in record:
                latest[record["file"]] = record
    counts, reasons = {"change": 0, "nothing": 0, "refused": 0}, {}
    for record in latest.values():
        if record.get("status") == "failed":
            counts["refused"] += 1
            message = str((record.get("error") or {}).get("message") or "unknown error")
            reason = " ".join(re.split(r"[:(]", message)[0].split()[:6])  # the kind of refusal, not the file's details
            reasons[reason] = reasons.get(reason, 0) + 1
        elif any(step.get("changed") for step in record.get("steps") or []):
            counts["change"] += 1
        else:
            counts["nothing"] += 1
    top = sorted(reasons.items(), key=lambda kv: -kv[1])
    text = " · ".join(f"{n} {reason}" for reason, n in top[:3]) + (" · …" if len(top) > 3 else "")
    return counts, text


def _fixlog_lines(run: dict) -> list[dict]:
    argv, cwd = run["argv"], Path(run.get("cwd") or ".")
    fixlog = cwd / (argv[argv.index("--fixlog") + 1] if "--fixlog" in argv[:-1] else "fixlog.jsonl")
    try:
        return [json.loads(line) for line in fixlog.read_text().splitlines() if run["run_id"] in line]
    except (OSError, ValueError):
        return []


def _classify_summary(run: dict) -> str:
    """' — 675 blocking: rule + fix 94 · no rule 400 · rule, no fix 45 · review 90 · upstream 46', from the summary
    esgf-fix-tool >= 0.8 writes next to the report (<report>.classify.json); '' if there is none. These are findings,
    by what the rules say: whether a fix goes through on the files, only the dry run of step 4 tells."""
    report = next((a for a in run["argv"][2:] if a.endswith(".json") and not a.startswith("-")), None)
    if report is None:
        return ""
    path = Path(run.get("cwd") or ".") / report
    try:
        summary = json.loads(path.with_name(path.stem + ".classify.json").read_text())
        blocking = summary["blocking"]
        total = blocking["findings"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    parts = [f"{label} {blocking[key]}" for key, label in (
        ("fix", "rule + fix"), ("unknown", "no rule"), ("fix_missing", "rule, no fix"), ("review", "review"),
        ("upstream", "upstream")) if blocking.get(key)]
    text = f" — {total} blocking" + (f": {' · '.join(parts)}" if parts else "")
    known = sum((summary.get("known_checker_errors") or {}).values())
    text += f" · known checker errors {known}" if known else ""
    text += f" · checker crashed on {summary['unknown_checker_errors']} files" if summary.get("unknown_checker_errors") else ""
    return text


def _rerun(argv: list[str]) -> str:
    """The command line that runs a recorded command again, through tb."""
    return "tb " + shlex.join([Path(argv[0]).name, *argv[1:]])


def _output(argv: list[str]) -> str | None:
    for flag in ("-o", "--output"):
        if flag in argv[:-1]:
            return argv[argv.index(flag) + 1]
    return None


STAC_SUMMARY = "map2stac.json"  # map2stac writes it next to the items


def _stac_summary(stac_dir: str, run: dict) -> dict | None:
    """What a map2stac run found, from the summary it leaves next to the items (None: none, or an earlier run's):
    {"validated": bool, "text": "12 valid, 2 invalid, 1 not built"}."""
    try:
        summary = json.loads(Path(stac_dir, STAC_SUMMARY).read_text())
    except (OSError, ValueError):
        return None
    if summary.get("time", "") < run.get("start", "")[:19]:
        return None
    parts = ([f"{summary.get('valid', 0)} valid", f"{summary.get('invalid', 0)} invalid"] if summary.get("validated")
             else [f"{summary.get('built', 0)} built"])
    if summary.get("not_built"):
        parts.append(f"{summary['not_built']} not built")
    return {"validated": bool(summary.get("validated")), "text": ", ".join(parts)}


def _stac_progress(stac_dir: str, run: dict) -> str:
    """'n/total mapfiles (p%), i invalid, ~t left' for a running map2stac, from the summary it rewrites after each
    mapfile. '' if unknown (not started writing yet, or an earlier run's summary)."""
    try:
        summary = json.loads(Path(stac_dir, STAC_SUMMARY).read_text())
        started = datetime.fromisoformat(run["start"])
    except (OSError, ValueError, KeyError):
        return ""
    if summary.get("time", "") < run.get("start", "")[:19] or summary.get("finished", True):
        return ""
    done, total = summary.get("done", 0), summary.get("mapfiles", 0)
    if not total:
        return ""
    text = f"{done}/{total} mapfiles ({100 * done / total:.0f}%)"
    bad = [f"{summary[k]} {k.replace('_', ' ')}" for k in ("invalid", "not_built") if summary.get(k)]
    text += "".join(f", {b}" for b in bad)
    if 0 < done < total:
        spent = (datetime.now(UTC) - started).total_seconds()
        text += f", ~{_duration(spent / done * (total - done))} left"
    return text


def steps_of(simu: str, records: list[dict], runs: list[dict], log: Path, months: int, today: date) -> dict:
    """Each step of one simulation: state, detail, date and the command to run; the current step."""
    # reopen / restart start a new window for the steps they reset: restart --from N resets steps N-11 (--from 1:
    # every step), reopen steps 3-11. A step only counts what happened after the latest reset reaching it.
    resets = sorted((r for r in records if r["milestone"] in ("reopened", "restarted")), key=lambda r: r["time"])
    window = resets[-1]["time"] if resets else ""

    def since(step):
        return max((r["time"] for r in resets if _reset_step(r) <= step), default="")
    reached = {}
    for r in sorted(records, key=lambda r: r["time"]):
        m = r["milestone"]
        if m in MILESTONE_STEP and r["time"] >= since(1 if m in PERMANENT else MILESTONE_STEP[m]):
            reached[m] = r  # the last one
    abandoned = max((r for r in records if r["milestone"] == "abandoned" and r["time"] > window),
                    key=lambda r: r["time"], default=None)
    work = reached.get("copied", {}).get("work")
    found, previews = [], []  # (kind, run, start), oldest first
    for run in sorted(runs, key=lambda r: r.get("start", "")):
        if run.get("argv") and _names(run, simu, work):
            kind = run_kind(run["argv"], work)
            if kind:
                (previews if kind[1] else found).append((kind[0], run, run.get("start", "")))
    # Commands name this simulation's own paths: the shell's $WORK / $RUN may be another simulation's.
    # $PROJECT, $DRS_ROOT, $VERSION, $DRS_SIMU, $COPY_ONLY come from etb-env.sh; the QA tests are written out.
    w = work or "$WORK"
    rd = str(_run_dir(work, simu)) if work else "$RUN"
    src = reached.get("copied", {}).get("src") or "$SRC"
    steps = {i: {"step": i, "name": STEPS[i - 1], "state": "todo", "detail": "", "date": "", "command": "",
                 "alternative": ""}
             for i in STEPS_RANGE}

    # a job command -> the same step on the login node, without a job (a short step: a few files); both are shown
    alternatives = {}

    def alt(job, here):
        """The job if the site has one (and `here` as its alternative), else `here`."""
        if job:
            alternatives[job] = here
        return job or here

    def put(i, state, detail, source=None, command=""):
        when = (source or {}).get("start") or (source or {}).get("time") or ""
        steps[i].update(state=state, detail=detail, date=when[:10], command=command,
                        alternative=alternatives.get(command, "") if command else "")

    def from_run(i, run, label, ok=None, fail=None, look=None):
        state = run_state(run, log)
        if state == "ok":
            ok_state, ok_detail, *ok_command = ok or ("done", f"{label} (exit 0)")
            put(i, ok_state, ok_detail, run, ok_command[0] if ok_command else "")
        elif state == "running":
            put(i, "running", f"{label} running since {run['start'][:16].replace('T', ' ')}", run)
        elif state == "dead":
            put(i, "dead", f"{label} stopped with no end record (killed?): run it again", run, _rerun(run["argv"]))
        else:
            put(i, "failed", fail or f"{label} exit {run.get('exit_code')}", run, look or _rerun(run["argv"]))

    def last(*kinds, step=1):  # the latest run of these kinds that counts for this step
        return next(((k, r) for k, r, start in reversed(found) if k in kinds and start >= since(step)), (None, None))

    def previewed(kind, after="", step=1):
        """The latest finished preview of this kind: exit 0, or exit 1 (some files or pairs would fail)."""
        return next((r for k, r, start in reversed(previews) if k == kind and start >= max(after, since(step)) and (
            run_state(r, log) == "ok" or (run_state(r, log) == "failed" and r.get("exit_code") == 1))), None)

    # 1-2: once per simulation, whatever the window
    if "copied" in reached:
        put(1, "done", f"copied, {reached['copied'].get('files', '?')} files", reached["copied"])
    elif (run := last("copy", step=1)[1]):
        from_run(1, run, "etb copy", fail="etb copy: files differ in WORK, see its output")
    elif os.environ.get("ETB_SIMU") == simu and not os.environ.get("ETB_SRC", "?"):
        # etb-env.sh of this simulation found no single source folder (tb0 passes the shell's SIMU and SRC): the
        # copy (job or not) would copy nothing; the job stopped with "SRC not set" in its .err
        put(1, "todo", f"SRC not set: etb-env.sh found no single source folder for {simu} (0 or several matches,"
                       f" its warning lists them); set the right one, then the copy:"
                       f" SRC=/ccc/.../{simu} . $ETB_ENV {simu}",
            command=f'ls -d "${{GENCMIP7:-/ccc/work/cont003/gencmip7}}"/*/IGCM_OUT/*/PROD/*/{simu}')
    else:
        check = "tb etb copy $SRC $WORK --only $COPY_ONLY"
        job = _job("COPY", simu)
        put(1, "todo", "copy SRC to WORK: the copy job (it checks the copy and records the milestone at the end)"
            if job else "copy SRC to WORK (big simulation: a parallel copy job first, then this to check)",
            command=alt(job, check))
    if (run := last("deduplicate", step=2)[1]):
        from_run(2, run, "deduplicate", fail="deduplicate exit 1: some pairs failed, both files kept",
                 look=f"grep '\"status\": \"failed\"' {rd}/deduplicate.jsonl | tail -5")
    elif previewed("deduplicate", step=2):
        put(2, "todo", "dry run done: now for real (apply also deduplicates, so this can be skipped)",
            command=f"tb esgf-fix-tool deduplicate {w} --only-under {w} --fixlog {rd}/deduplicate.jsonl")
    else:
        put(2, "todo", "dry run first", command=f"tb esgf-fix-tool deduplicate {w} --only-under {w} --dry-run "
                                                f"--fixlog {rd}/deduplicate.preview.jsonl")

    # 3-4: the QA -> fix loop, done when classify exits 0
    def report(k):
        return f"{rd}/qa_{k}/qa_result_*[0-9a-f].json"

    qa_job = _job("QA", simu)  # finds the iteration itself, resumes a cut run, then runs classify

    def qa(k):
        here = f"tb esgqa {QA_TESTS} -o {rd}/qa_{k} {w}"
        return alt(qa_job, f"{here} && {classify(k)}") if qa_job else here

    def classify(k):
        return f"tb esgf-fix-tool classify {report(k)}" + (f" --previous {report(k - 1)}" if k > 1 else "")

    def look(k):
        """The command to read a blocking classify: recorded (tb), so that with new rules (a new image) etb todo goes
        on with what they say. With the same rules, the plan already written stays (no loop): see the classify below."""
        return f"{classify(k)} --show 30"

    rules_now = _rules_digest()  # this image's rules: a plan written with others is written again

    def plan_facts(run):
        """{"plan", "rules", "files"} of a plan run: from its end record (etb >= this version), else the file."""
        facts = run.get("facts") or {}
        if "files" in facts:
            return facts
        return _read_plan(Path(run.get("cwd") or ".") / (_output(run["argv"]) or f"{rd}/fixplan_{n}.json"))

    apply_job = _job("APPLY", simu)  # writes the plan if needed, then applies it (DRYRUN=1: dry run)
    # the same over several jobs: run on the login node, it writes the plan if needed and submits the shards
    shards_job = _job("APPLY_SHARDS", simu)

    def apply(plan, dry):
        here = (f"tb esgf-fix-tool apply {plan or f'{rd}/fixplan_{n}.json'} --only-under {w} --workers 8 "
                + (f"--dry-run --fixlog {rd}/fixlog.dry-run.jsonl" if dry else f"--fixlog {rd}/fixlog.jsonl"))
        if plan is None:  # the job writes the plan first
            here = f"tb esgf-fix-tool plan {report(n)} -o {rd}/fixplan_{n}.json && {here}"
        if shards_job or apply_job:
            return alt(("DRYRUN=1 " if dry else "") + (shards_job or apply_job), here)
        return here

    put(3, "todo", "QA iteration 1" + ("" if qa_job else " (big simulation: better as a job)"), command=qa(1))

    def nothing_to_fix(n, source=None, applied=False):
        """An empty plan: applying it changes nothing, and a new QA would find the same findings again."""
        put(4, "failed", f"fix iteration {n}: the plan is empty{', nothing was fixed' if applied else ''} — "
                         "nothing the tool can fix, a new QA would find the same: a decision or a rule is needed",
            source, look(n))

    def shard_command(k, total, plan_path):
        if apply_job:
            return f"SHARD={k}/{total} RESUME=1 {apply_job}"
        return (f"tb esgf-fix-tool apply {plan_path} --only-under {w} --workers 8 --shard {k}/{total} "
                f"--resume '{rd}/fixlog*.jsonl' --fixlog {rd}/fixlog.shard-{k}.jsonl")

    def resume_command(plan_path):
        if apply_job:
            return f"RESUME=1 {apply_job}"
        return (f"tb esgf-fix-tool apply {plan_path} --only-under {w} --workers 8 --resume '{rd}/fixlog*.jsonl' "
                f"--fixlog {rd}/fixlog.jsonl")

    def settle(applies, n):
        """Step 4 from every apply run of fix iteration n (one plan): a whole run, a resume, or K shards."""
        if not applies:
            return
        plan_path = _plan_path(applies[-1])
        runs = [r for r in applies if _plan_path(r) == plan_path]
        states = {r["run_id"]: run_state(r, log) for r in runs}
        newest = {}  # only the latest attempt of each shard (or of the whole plan) can still be running
        for r in runs:
            newest[_shard(r["argv"]) or "whole"] = r
        running = [r for r in newest.values() if states[r["run_id"]] == "running"]
        progress = _plan_progress(runs, running)
        suffix = f": {progress}" if progress else ""
        whole = [r for r in runs if _shard(r["argv"]) is None]
        sharded = [r for r in runs if _shard(r["argv"]) is not None]
        total = _shard(sharded[-1]["argv"])[1] if sharded else 0
        latest = {}  # shard k -> its latest run
        for r in sharded:
            if _shard(r["argv"])[1] == total:
                latest[_shard(r["argv"])[0]] = r
        last = runs[-1]

        def finished(r):  # to the end: exit 0, or exit 1 = some files failed (they come back in the next QA)
            return states[r["run_id"]] == "ok" or (states[r["run_id"]] == "failed" and r.get("exit_code") == 1)
        complete = (whole and finished(whole[-1]) and (not sharded or whole[-1] is last)) or (
            total and len(latest) == total and all(finished(r) for r in latest.values()))
        if running:
            what = (f"apply, fix iteration {n}, shard{'s' if len(running) > 1 else ''} "
                    + ", ".join(f"{_shard(r['argv'])[0]}/{total}" for r in running) if sharded and
                    all(_shard(r["argv"]) for r in running) else f"apply, fix iteration {n}")
            put(4, "running", f"{what} running since {running[0]['start'][:16].replace('T', ' ')}{suffix}",
                running[0])
            return
        if complete and _plan_size(plan_path) == 0:
            nothing_to_fix(n, last, applied=True)
            return
        if complete:
            failures = [r for r in (list(latest.values()) if total else [whole[-1]]) if states[r["run_id"]] != "ok"]
            counts, reasons = _run_summary(runs)
            if sum(counts.values()):
                # what went well, what went wrong, file by file
                tally = (f"{sum(counts.values())} files: changed {counts['change']} · nothing to change "
                         f"{counts['nothing']} · failed {counts['refused']}" + (f" ({reasons})" if reasons else ""))
                if counts["refused"]:
                    tally += ": the failed files come back in the next QA"
                elif failures:
                    codes = ", ".join(sorted({str(r.get("exit_code")) for r in failures}))
                    tally += (f" — but {len(failures)} run{'s' if len(failures) > 1 else ''} ended with exit {codes}, "
                              "no failed file in the fixlogs: see the job logs")
            else:  # no fixlog to read: the exit codes only
                tally = ("some files failed, they come back in QA" if failures else "exit 0") + suffix.replace(":", ";", 1)
            put(4, "done", f"apply, fix iteration {n} — {tally}", last)
            put(3, "next", f"QA iteration {n + 1}", last, qa(n + 1))
            return
        if sharded and not (whole and whole[-1] is last):
            bad = [(k, r) for k, r in sorted(latest.items()) if states[r["run_id"]] != "ok"]
            missing = [k for k in range(1, total + 1) if k not in latest]
            if bad:
                k, r = bad[0]
                state = states[r["run_id"]]
                why = "stopped with no end record (killed?)" if state == "dead" else f"exit {r.get('exit_code')}"
                put(4, state, f"apply, fix iteration {n}, shard {k}/{total} {why}{suffix}", r,
                    shard_command(k, total, plan_path))
            else:
                put(4, "next", f"fix iteration {n}: shard{'s' if len(missing) > 1 else ''} "
                               f"{', '.join(map(str, missing))} of {total} still to run{suffix}", last,
                    shard_command(missing[0], total, plan_path))
            return
        state = states[last["run_id"]]
        if state == "dead":
            put(4, "dead", f"apply, fix iteration {n} stopped with no end record (killed?): resume it{suffix}",
                last, resume_command(plan_path))
        else:
            put(4, "failed", f"apply, fix iteration {n}: exit {last.get('exit_code')}, some files failed{suffix}",
                last, f"grep '\"status\": \"failed\"' {rd}/fixlog*.jsonl | tail -3")

    def plan_written(run, start):
        """Step 4 once a plan is written (or kept by a classify with the same rules); False if it is stale."""
        nonlocal plan, planned
        facts = plan_facts(run)
        if rules_now and facts.get("rules") and facts["rules"] != rules_now:
            # written with other rules (an older image): its dry runs do not count, plan again with these rules
            plan, planned = None, "~"  # "~" sorts after every date: no dry run of it counts
            put(4, "next", f"fix iteration {n}: the plan was written with other rules ({facts['rules'][:12]}, this "
                           f"image: {rules_now[:12]}): plan again, then the dry run", run, apply(None, dry=True))
            return False
        plan, planned = _output(run["argv"]) or f"{rd}/fixplan_{n}.json", start
        if facts.get("files", _plan_size(str(Path(run.get("cwd") or ".") / plan))) == 0:
            nothing_to_fix(n, run)
        else:
            put(4, "next", f"fix iteration {n}: fixplan written, dry run first", run, apply(plan, dry=True))
        return True

    n, plan, planned, applies, plan_run = 0, None, "", [], None
    for kind, run, start in found:
        if start < since(3) or kind not in ("qa", "classify", "plan", "apply"):
            continue
        number = re.search(r"qa_(\d+)", " ".join(run["argv"]))
        state = run_state(run, log)
        if kind in ("qa", "classify") and applies:
            settle(applies, n)
            applies = []
            plan = plan_run = None
        if kind == "qa":
            n = int(number.group(1)) if number else n + 1
            from_run(3, run, f"QA iteration {n}", ok=("next", f"iteration {n}: QA done, now classify", classify(n)))
            if state == "dead" and qa_job:  # the job resumes the cut run (esgqa -r)
                steps[3]["command"] = qa_job
            if state == "ok" and steps[4]["state"] == "next":
                put(4, "todo", "")
        elif kind == "classify":
            n = int(number.group(1)) if number else n
            code = run.get("exit_code")
            # classify again on the same QA: with the same rules as the plan written (the facts say), that plan and
            # its dry runs still hold, a look changes nothing; with other rules (or unknown), they are past
            rules = (run.get("facts") or {}).get("rules")
            keep = bool(plan and plan_run and rules and code != 0 and state not in ("running", "dead")
                        and rules == plan_facts(plan_run).get("rules"))
            if state not in ("running", "dead") and not keep:
                plan, planned, plan_run = None, start, None
            if state in ("running", "dead"):
                from_run(3, run, f"classify qa_{n}")
            elif code == 0:
                put(3, "done", f"iteration {n}: classify exit 0 (clean){_classify_summary(run)}", run)
                if steps[4]["state"] != "done":
                    put(4, "done", "not needed", run)
            elif code == 10:
                put(3, "done", f"iteration {n}: classify exit 10 (known){_classify_summary(run)}", run)
                if shards_job or apply_job:
                    put(4, "next", f"fix iteration {n}: plan + dry run, as {'jobs' if shards_job else 'a job'}", run,
                        apply(None, dry=True))
                else:
                    put(4, "next", f"fix iteration {n}: plan the fixes", run,
                        f"tb esgf-fix-tool plan {report(n)} -o {rd}/fixplan_{n}.json")
            else:
                put(3, "failed", f"iteration {n}: classify exit {code}, {DECISIONS.get(code, 'error')}"
                                 f"{_classify_summary(run)}", run, look(n))
                if code in (20, 21, 40):  # what the tool knows can be fixed meanwhile (not 30: the fixes don't work)
                    put(4, "next", f"fix iteration {n}: meanwhile, the fixable findings: "
                                   + (f"plan + dry run, as {'jobs' if shards_job else 'a job'}"
                                      if shards_job or apply_job else "plan the fixes"), run,
                        apply(None, dry=True) if shards_job or apply_job
                        else f"tb esgf-fix-tool plan {report(n)} -o {rd}/fixplan_{n}.json")
            if keep and code in (10, 20, 21, 40):
                plan_written(plan_run, planned)  # the same plan goes on (its dry runs count, below)
        elif kind == "plan" and state == "ok" and steps[4]["state"] == "next":
            plan_run = run
            plan_written(run, start)
        elif kind == "apply":
            applies.append(run)
    settle(applies, n)
    if applies:
        plan = plan_run = None
    # the dry run of the current plan: one whole run, or K shards (DRYRUN=1 SHARDS=... bash apply-job.sh)
    dries, total = [], 0
    for k, r, start in previews:
        if k == "apply" and start >= max(since(4), planned):
            dries.append(r)
    if dries and (shard := _shard(dries[-1]["argv"])):
        total = shard[1]
        latest = {}  # shard k -> its latest dry run
        for r in dries:
            if (s := _shard(r["argv"])) and s[1] == total:
                latest[s[0]] = r
        dries = [latest[k] for k in sorted(latest)]
    elif dries:
        dries = dries[-1:]
    if dries and steps[4]["state"] in ("next", "todo"):
        states = {r["run_id"]: run_state(r, log) for r in dries}

        def dry_finished(r):  # to the end: exit 0, or exit 1 = some files would fail
            return states[r["run_id"]] == "ok" or (states[r["run_id"]] == "failed" and r.get("exit_code") == 1)

        running = [r for r in dries if states[r["run_id"]] == "running"]
        progress = _plan_progress(dries, running)
        what = f"apply dry run{f' ({len(dries)}/{total} shards)' if total else ''}"
        if running:
            put(4, "running", f"{what} running since {running[0]['start'][:16].replace('T', ' ')}"
                              + (f": {progress}" if progress else ""), running[0])
        elif all(dry_finished(r) for r in dries) and (not total or len(dries) == total):
            if plan and steps[4]["state"] == "next":
                counts, reasons = _run_summary(dries)
                tally = (f"{sum(counts.values())} files: would change {counts['change']} · nothing to change "
                         f"{counts['nothing']} · refused {counts['refused']}" + (f" ({reasons})" if reasons else ""))
                if not sum(counts.values()) and _plan_size(_plan_path(dries[-1])) == 0:
                    nothing_to_fix(n)
                elif counts["refused"] and not counts["change"]:
                    # the known fixes do not go through on these files: applying would change nothing
                    put(4, "failed", f"fix iteration {n}: dry run done, nothing would change — {tally}: "
                                     "a decision or a rule is needed", None, look(n))
                else:
                    put(4, "next", f"fix iteration {n}: dry run done — {tally}"
                                   + (": the refused files stay for the next QA" if counts["refused"] else "")
                                   + ", now for real", None, apply(plan, dry=False))
        elif total:
            bad = next((r for r in dries if not dry_finished(r)), None)
            missing = [k for k in range(1, total + 1) if k not in {_shard(r["argv"])[0] for r in dries}]
            k = _shard(bad["argv"])[0] if bad else missing[0]
            why = ("stopped with no end record (killed?)" if states[bad["run_id"]] == "dead"
                   else f"exit {bad.get('exit_code')}") if bad else "still to run"
            put(4, "dead" if bad and states[bad["run_id"]] == "dead" else "failed" if bad else "next",
                f"apply dry run, shard {k}/{total} {why}" + (f": {progress}" if progress else ""), bad,
                f"DRYRUN=1 SHARD={k}/{total} {apply_job}" if apply_job else _rerun(bad["argv"]) if bad else "")
        elif states[dries[0]["run_id"]] == "dead":
            put(4, "dead", "apply dry run stopped with no end record (killed?): run it again"
                           + (f" ({progress})" if progress else ""), dries[0],
                apply(plan, dry=True) if shards_job or apply_job else _rerun(dries[0]["argv"]))

    # 5-8: confirmed by milestones; the log says how far the step went before that
    def repack(option):
        # -z 2: the zlib level of repack-job.sh (cmip7repack's default is 4: smaller files, slower)
        return f"tb sh -c 'find \"$1\" -name \"*.nc\" -print0 | xargs -0 cmip7repack {option} -z 2' _ {w}"

    repack_job = _job("REPACK", simu)  # the real run (-o) as a job, files in parallel
    # over several jobs, run on the login node: the preview (DRYRUN=1, cmip7repack -x) and the real run
    repack_shards = _job("REPACK_SHARDS", simu)

    def repack_group(kind_runs):
        """The latest attempt: one whole run, or the latest run of each of K shards; (runs, K)."""
        if not kind_runs:
            return [], 0
        shard = _repack_shard(kind_runs[-1]["argv"])
        if shard is None:
            return kind_runs[-1:], 0
        latest = {}
        for r in kind_runs:
            if (s := _repack_shard(r["argv"])) and s[1] == shard[1]:
                latest[s[0]] = r
        return [latest[k] for k in sorted(latest)], shard[1]

    def repack_shards_state(group, total, preview, check=False):
        """For K shards: (state, detail, source, command) while they are not all finished, else None."""
        states = {r["run_id"]: run_state(r, log) for r in group}
        what = "packing check" if check else f"cmip7repack{' preview (-x)' if preview else ''}"

        def finished(r):  # a preview or a check may end with exit 1 (some files would fail / not packed)
            return states[r["run_id"]] == "ok" or ((preview or check) and states[r["run_id"]] == "failed"
                                                    and r.get("exit_code") == 1)
        running = [r for r in group if states[r["run_id"]] == "running"]
        if running:
            ks = ", ".join(f"{_repack_shard(r['argv'])[0]}/{total}" for r in running)
            progress = "" if check else _repack_progress(group, running)
            return ("running", f"{what}, shard{'s' if len(running) > 1 else ''} {ks} running since "
                               f"{running[0]['start'][:16].replace('T', ' ')}" + (f": {progress}" if progress else ""),
                    running[0], "")
        if all(finished(r) for r in group) and len(group) == total:
            return None
        bad = next((r for r in group if not finished(r)), None)
        k = _repack_shard(bad["argv"])[0] if bad else next(
            k for k in range(1, total + 1) if k not in {_repack_shard(r["argv"])[0] for r in group})
        again = (f"CHECK=1 SHARD={k}/{total} {repack_job}" if check else f"DRYRUN=1 SHARD={k}/{total} {repack_job}"
                 if preview else f"SHARD={k}/{total} RESUME=1 {repack_job}") if repack_job else ""
        if bad is None:
            return "next", f"{what}, shard {k}/{total} still to run", None, again
        state = states[bad["run_id"]]
        why = "stopped with no end record (killed?)" if state == "dead" else f"exit {bad.get('exit_code')}"
        return state, f"{what}, shard {k}/{total} {why}", bad, again or _rerun(bad["argv"])

    reals = [r for k, r, start in found if k == "repack" and start >= since(5)]
    tries = [r for k, r, start in previews if k == "repack" and start >= since(5)]
    checks = [r for k, r, start in found if k == "repack-check" and start >= since(5)]
    failed_list = f"{rd}/repack-check.failed"

    def checked(repacked, label):
        """After a finished repack: the packing check (check_cmip7_packing on every file) must pass before the
        milestone; the files it lists as not packed are repacked again (AGAIN=1), then checked again."""
        later = [r for r in checks if r.get("start", "") >= repacked.get("start", "")]
        if not later:
            here = (f"tb sh -c ': > \"$2\"; find \"$1\" -name \"*.nc\" | while read -r f; do check_cmip7_packing \"$f\" "
                    f"> /dev/null 2>&1 || echo \"$f\" >> \"$2\"; done; test ! -s \"$2\"' _ {w} {failed_list}")
            put(5, "next", f"{label}: now check the packing of every file (check_cmip7_packing)", repacked,
                alt(f"CHECK=1 {repack_shards or repack_job}" if repack_shards or repack_job else "", here))
            return
        group, total = repack_group(later)
        if total and (pending := repack_shards_state(group, total, preview=False, check=True)):
            put(5, *pending[:3], command=pending[3])
            return
        if not total and run_state(group[0], log) in ("running", "dead"):
            from_run(5, group[0], "packing check")
            return
        bad = sum(len(Path(p).read_text().split("\n")) - 1 for p in Path(rd).glob("repack-check.failed*")) if work else 0
        if any(run_state(r, log) != "ok" for r in group):
            here = (f"tb sh -c 'sort -u \"$1\"/repack-check.failed* | xargs -d \"\\n\" -n 1 cmip7repack -o -z 2' _ {rd}")
            put(5, "failed", f"packing check: {bad or 'some'} file{'s' if bad != 1 else ''} not packed ({failed_list}*): "
                             "repack them again, then check again", group[-1],
                alt(f"AGAIN=1 {repack_job}" if repack_job else "", here))
        else:
            put(5, "next", f"{label}, packing checked (every file packed): record the milestone", group[-1],
                f"tb etb done {simu} fixed")

    if "fixed" in reached:
        put(5, "done", "milestone fixed", reached["fixed"])
    elif reals and (group := repack_group(reals))[1]:
        pending = repack_shards_state(*group, preview=False)
        if pending:
            put(5, *pending[:3], command=pending[3])
        else:
            checked(group[0][-1], f"repacked ({group[1]} shards)")
    elif reals and run_state(reals[-1], log) == "ok":
        checked(reals[-1], "repacked")
    elif reals:
        run = reals[-1]
        from_run(5, run, "cmip7repack")
        if steps[5]["state"] == "running" and (progress := _repack_progress([run], [run])):
            steps[5]["detail"] += f": {progress}"
        if steps[5]["state"] in ("dead", "failed") and (repack_shards or repack_job):
            steps[5]["command"] = f"RESUME=1 {repack_shards}" if repack_shards else repack_job
    elif tries and (group := repack_group(tries))[1] and (pending := repack_shards_state(*group, preview=True)):
        put(5, *pending[:3], command=pending[3])
    elif tries and (group[1] or previewed("repack", step=5)):
        put(5, "todo", "preview done: now for real, in place (-o)", command=alt(repack_shards or repack_job, repack("-o")))
    else:
        put(5, "todo", "preview first (-x)" + (", as jobs" if repack_shards else ""),
            command=alt(f"DRYRUN=1 {repack_shards}" if repack_shards else "", repack("-x")))
    if "linked" in reached:
        put(6, "done", f"milestone linked {reached['linked'].get('note') or ''}".strip(), reached["linked"])
    elif (run := last("drs", step=6)[1]):
        if "--link" not in run["argv"]:
            put(6, "failed", "esgdrs make upgrade WITHOUT --link: the files were moved out of WORK", run)
        else:
            from_run(6, run, "esgdrs make upgrade --link",
                     ok=("next", "linked: check a DRS file has 2 links (stat -L -c %h), then record it",
                         f"tb etb done {simu} linked --note v$VERSION"))
    elif previewed("drs", step=6):
        put(6, "todo", "tree checked (set DRS_SIMU from it): now for real, by hard link",
            command=f"tb esgdrs make upgrade -p $PROJECT --root $DRS_ROOT --version $VERSION --link {w}")
    else:
        put(6, "todo", "preview the DRS tree first", command=f"tb esgdrs make tree -p $PROJECT --root $DRS_ROOT {w}")
    final = f"{rd}/qa_final/qa_result_*[0-9a-f].json"
    # 7 final QA: the gate on the DRS, done when classify --final exits 0
    kind, run = last("final-qa", "final-classify", "final-fix", step=7)
    final_job = _job("FINAL_QA", simu)  # esgqa on the DRS then classify --final, as a job
    final_qa = final_job or (f"tb esgqa {QA_TESTS} -b /files/ -o {rd}/qa_final $DRS_SIMU && "
                             f"tb esgf-fix-tool classify {final} --final")
    if kind == "final-qa":
        from_run(7, run, "final QA", ok=("next", "final QA done: the final gate",
                                         f"tb esgf-fix-tool classify {final} --final"))
        if steps[7]["state"] in ("dead", "failed") and final_job:
            steps[7]["command"] = final_job
    elif kind == "final-classify" and run_state(run, log) in ("running", "dead"):
        from_run(7, run, "classify --final")
    elif kind == "final-classify" and run_state(run, log) == "ok":
        put(7, "done", f"final gate passed (classify --final exit 0){_classify_summary(run)}", run)
    elif kind == "final-classify":
        code = run.get("exit_code")
        put(7, "failed", f"classify --final exit {code}, {DECISIONS.get(code, 'error')}{_classify_summary(run)}", run,
            f"tb esgf-fix-tool classify {final} --final --show 30")
    elif kind == "final-fix" and run_state(run, log) in ("running", "dead"):
        from_run(7, run, "apply on the DRS files")
    elif kind == "final-fix" and run_state(run, log) == "ok" or kind == "final-fix" and run.get("exit_code") == 1:
        # fixed in the DRS after the final gate (apply --break-hardlinks): the final QA again, the old one set aside
        counts, reasons = _run_summary([run])
        tally = (f"changed {counts['change']} · nothing to change {counts['nothing']} · failed {counts['refused']}"
                 + (f" ({reasons})" if reasons else "")) if sum(counts.values()) else f"exit {run.get('exit_code')}"
        put(7, "next", f"fixed on the DRS files — {tally}: link WORK to them again (ln -f), then the final QA again",
            run, f"mv {rd}/qa_final {rd}/qa_final.before-{today:%Y%m%d} && {final_qa}")
    elif kind == "final-fix":
        put(7, "failed", f"apply on the DRS files: exit {run.get('exit_code')}", run,
            f"grep '\"status\": \"failed\"' {rd}/fixlog*.jsonl | tail -3")
    else:
        put(7, "todo", "final QA on the DRS", command=alt(final_job, f"tb esgqa {QA_TESTS} -b /files/ -o {rd}/qa_final $DRS_SIMU"
                                                          + (f" && tb esgf-fix-tool classify {rd}/qa_final/qa_result_*[0-9a-f].json --final"
                                                             if final_job else "")))
    # 8 mapfiles: one per dataset, in <variant>/.mapfiles of the DRS (each variant folder of $DRS_SIMU)
    mapfile_job = _job("MAPFILE", simu)
    mapfile_run = last("mapfile", step=8)[1]
    mapdirs = mapfile_dirs(mapfile_run["argv"]) if mapfile_run else []
    where = ", ".join(mapdirs) if mapdirs else f"<variant>/{MAPFILES} of the DRS"
    if mapfile_run:
        maps = sum(len(list(Path(d).glob("*.map"))) for d in mapdirs)
        from_run(8, mapfile_run, "esgmapfile make", ok=("done", f"{maps} mapfiles in {where}"))
        if steps[8]["state"] == "running" and (progress := _mapfile_progress(mapfile_run)):
            steps[8]["detail"] += f": {progress}"
        if steps[8]["state"] == "dead" and mapfile_job:
            steps[8]["command"] = mapfile_job
    else:
        put(8, "todo", f"one mapfile per dataset, in <variant>/{MAPFILES} of the DRS (checksums: better as a job)",
            command=alt(mapfile_job, mapfile_loop_command("$PROJECT", rd, "8", "$DRS_SIMU")))
    # 9 pre-test publication: the STAC items esgpublish would send, built from the mapfiles and validated against
    # the schema esgvoc generates, offline (map2stac). Only a run after the latest mapfiles counts.
    stac_dir = f"{rd}/stac"
    stac_job = _job("STAC", simu)
    stac_here = (f"tb map2stac {' '.join(mapdirs) or '$DRS_SIMU'} --data-node $ESGF_DATA_NODE "
                 f"--data-root $DRS_ROOT=$ESGF_DATA_ROOT --esgvoc-schema -o {stac_dir}")
    stac_run = last("stac", step=9)[1]
    if stac_run and mapfile_run and stac_run.get("start", "") < mapfile_run.get("start", ""):
        put(9, "todo", "mapfiles made again since the last map2stac: test them again", command=alt(stac_job, stac_here))
    elif stac_run:
        summary = _stac_summary(stac_dir, stac_run) if work else None
        found_text = f": {summary['text']}" if summary else ""
        code = stac_run.get("exit_code")
        problems = {1: "items not valid against the schema", 3: "mapfiles that could not be made into an item"}
        from_run(9, stac_run, "map2stac", ok=("done", f"STAC items{found_text or ' built'} in {stac_dir}"),
                 fail=f"map2stac exit {code}: {problems.get(code, 'error')}{found_text}",
                 look=f"grep -B3 -A8 -e '\"status\": \"invalid\"' -e '\"status\": \"not built\"' "
                      f"{stac_dir}/{STAC_SUMMARY} | head -80")
        if steps[9]["state"] == "done" and summary and not summary["validated"]:
            put(9, "todo", "items built but not validated: map2stac --esgvoc-schema", stac_run,
                command=alt(stac_job, stac_here))
        if steps[9]["state"] == "dead" and stac_job:
            steps[9]["command"] = stac_job
        if steps[9]["state"] == "running" and (progress := _stac_progress(stac_dir, stac_run)):
            steps[9]["detail"] += f": {progress}"
    else:
        put(9, "todo", f"build the STAC items from the mapfiles ({where}), validate them against the esgvoc "
                       "schema (offline)",
            command=alt(stac_job, stac_here))
    # 10 publication: from the ESGF VM, outside the image
    if "published" in reached:
        put(10, "done", "milestone published", reached["published"])
    else:
        put(10, "todo", f"publish from the ESGF VM with the mapfiles in {where}, then record it",
            command=f"tb etb done {simu} published")
    removable = None
    if "src-removed" in reached:
        put(11, "done", "milestone src-removed", reached["src-removed"])
    elif "published" in reached:
        removable = _add_months(date.fromisoformat(reached["published"]["time"][:10]), months)
        days = (removable - today).days
        if days <= 0:
            put(11, "next", f"the source can be removed since {removable}",
                command=f"rm -r {src} && tb etb done {simu} src-removed")
        else:
            put(11, "waiting", f"rm -r the source possible from {removable} (in {days} days)")

    # a milestone vouches for the steps before it, even those the log does not show
    milestones = [m for m in reached if m != "src-removed"]
    top = max(milestones, key=MILESTONE_STEP.get, default=None)
    for i in range(1, MILESTONE_STEP[top] if top else 1):
        if steps[i]["state"] != "done":
            steps[i].update(state="skipped", command="",
                            detail=f"{steps[i]['detail'] or 'not seen in the log'} (milestone {top} recorded)")

    # a job submitted for a step with nothing recorded since: waiting in the queue or started, in progress too (its
    # command is not given again); ended with an error before recording anything: failed, see its log
    queued_dir = log.parent / "_runs" / simu   # where etb_msub writes, before the copy too (rd: '$RUN' then)
    for i, jobs in _queued(str(queued_dir), [start for _, _, start in found + previews], datetime.now(UTC)).items():
        if steps[i]["state"] in ("running", "dead"):
            continue
        waiting = [j for j in jobs if "started" not in j and "ended" not in j]
        started = [j for j in jobs if "started" in j and "ended" not in j]
        failed = [j for j in jobs if "ended" in j and str(j["ended"].get("exit_code")) != "0"]
        ids = lambda js: " ".join(j.get("job_id", "?") for j in js)  # noqa: E731
        s = lambda js: "s" if len(js) > 1 else ""  # noqa: E731
        if started:
            put(i, "running", f"job{s(started)} {ids(started)} started"
                              f" {started[0]['started'].get('time', '')[:16].replace('T', ' ')}, nothing recorded yet"
                              f" (e.g. dsync before its check){f', {len(waiting)} more waiting' if waiting else ''}"
                              f" (ccc_mpp -u $USER; its log in $ETB_LOGS/{simu}/)", started[0])
        elif waiting:
            put(i, "running", f"{len(waiting)} job{s(waiting)} submitted"
                              f" {waiting[0]['time'][:16].replace('T', ' ')}, waiting in the queue: {ids(waiting)}"
                              f" (ccc_mpp -u $USER); no longer listed there? it ended before its script started"
                              f" (ccc_macct <id>; its -o/-e folder missing?); cancelled (ccc_mdel) or ended so:"
                              f" remove {'them' if s(waiting) else 'it'} from {queued_dir}/{SUBMITTED}", waiting[0])
        elif failed and steps[i]["state"] not in ("done", "skipped"):
            put(i, "failed", f"job{s(failed)} {ids(failed)} ended with exit code"
                             f" {' '.join(str(j['ended'].get('exit_code')) for j in failed)} before recording anything:"
                             f" the cause is in its .err ($ETB_LOGS/{simu}/), then submit it again", failed[0]["ended"],
                command=steps[i]["command"])
    # something running or dead is what matters now; otherwise the first step not done
    active = [i for i in STEPS_RANGE if steps[i]["state"] in ("running", "dead")]
    current = active[-1] if active else next(
        (i for i in STEPS_RANGE if steps[i]["state"] not in ("done", "skipped")), None)
    # the operator went on past a blocked QA (something of steps 5-9 in the log): follow them, step 3 stays ✗
    went_on = any(k in ("repack", "drs", "final-qa", "final-classify", "mapfile", "stac") and start >= since(5)
                  for k, _, start in found + previews) or any(m in reached for m in ("fixed", "linked"))
    if current in (3, 4) and steps[3]["state"] == "failed" and went_on:
        current = next((i for i in range(5, len(STEPS) + 1) if steps[i]["state"] not in ("done", "skipped")), None)
    elif current == 3 and steps[3]["state"] == "failed" and steps[4]["state"] in ("next", "failed"):
        current = 4  # QA blocked on what needs a rule, a fix or a checker: the known fixes go on meanwhile
    for i in STEPS_RANGE:  # one ▶ only: the current step
        if i != current and steps[i]["state"] == "next":
            steps[i]["state"] = "todo"
    command = alternative = go_on = ""
    if abandoned:
        category = "abandoned"
        next_action = f"abandoned {abandoned['time'][:10]}" + (f": {abandoned['note']}" if abandoned.get("note") else "")
    elif current is None:
        category, next_action = "done", "nothing: done"
    else:
        if steps[current]["state"] == "todo":
            steps[current]["state"] = "next"
        category = "later" if steps[current]["state"] == "waiting" else "current"
        next_action = f"step {current} {STEPS[current - 1]}: {steps[current]['detail']}"
        if steps[current]["state"] == "running":
            # something is running: no command at all (not even going on), only wait for it
            next_action = f"IN PROGRESS — {next_action}"
        else:
            command = steps[current]["command"]
            alternative = steps[current]["alternative"]
            # the QA blocked (exit 20, 21, 40...): the operator may decide the rest can wait (held files, an
            # upstream finding) and go on; step 3 stays ✗ as a reminder
            if steps[3]["state"] == "failed" and current in (3, 4) and steps[5]["state"] in ("todo", "next"):
                go_on = steps[5]["command"]
    undo = _undo_commands(resets[-1] if resets else None, found, work, w, rd, simu)
    latest = max(reached.values(), key=lambda r: r["time"], default={})
    reset = resets[-1] if resets else None
    return {"simu": simu, "category": category, "current": current, "next": next_action, "command": command,
            "alternative": alternative, "go_on": go_on, "undo": undo,
            "milestone": latest.get("milestone"), "since": latest.get("time", "")[:10],
            "src": reached.get("copied", {}).get("src"),
            "src_removable_from": removable.isoformat() if removable else None,
            "reopened": window[:10] or None, "reset": _reset_text(reset),
            "work": reached.get("copied", {}).get("work"), "steps": list(steps.values()),
            "warnings": missing_evidence([r for r in reached.values()], runs,
                                         lambda m: since(MILESTONE_STEP.get(m, 3))) + _layout_warnings(work)}


STEPS_RANGE = range(1, len(STEPS) + 1)


def _status(info: dict) -> str:
    """One word for where a simulation stands, from its current step: RUNNING, DEAD, BLOCKED, TO DO, WAITING..."""
    if info["category"] in ("done", "abandoned"):
        return info["category"].upper()
    if info.get("undo"):
        return "UNDO"
    state = info["steps"][info["current"] - 1]["state"] if info["current"] else "done"
    return {"running": "RUNNING", "dead": "DEAD", "failed": "BLOCKED", "waiting": "WAITING"}.get(state, "TO DO")


def _command_lines(info: dict) -> list[str]:
    """The commands to run, each under its title, the usual one last (the line to copy when all is normal): going
    on past a blocked QA, then the same step without a job, then the next command. One command alone: as is."""
    lines = []
    if info.get("undo"):  # restart --from N: what the later steps left, before doing them again
        lines.append(f"first undo what the later steps left ({info.get('reset') or 'restart'}):")
        lines += [f"  {command}" for command in info["undo"]]
    choices = [(title, info.get(key)) for title, key in (
        ("if you decide to go on (your call):", "go_on"),
        ("without a job (a short step, on the login node):", "alternative"),
    ) if info.get(key)]
    if not choices and not lines:
        return [info["command"]] if info["command"] else []
    last = "then:" if info.get("undo") and not choices else "next, if everything is normal:"
    for title, command in [*choices, (last, info["command"])]:
        if command:
            lines += [title, f"  {command}"]
    return lines


def _reset_text(reset: dict | None) -> str | None:
    if not reset:
        return None
    what = "reopened" if reset["milestone"] == "reopened" else f"restarted from step {reset.get('from_step')}"
    return f"{what} {reset['time'][:10]}"


def _simulations(log: Path, runs: list[dict]) -> dict[str, list[dict]]:
    """Milestones per simulation, plus simulations whose etb copy has started but has no milestone yet."""
    found = read_milestones(log)
    for run in runs:
        if run.get("simu") and run.get("argv", [""])[:2] == ["etb", "copy"]:
            found.setdefault(run["simu"], [])
    return found


@app.command("todo")
def todo_command(
    simu: Annotated[str | None, typer.Argument(help="one simulation, step by step; default: one line each", callback=_simu_name)] = None,
    log: LogOption = DEFAULT_LOG,
    later: Annotated[bool, typer.Option("--later", help="the published ones, waiting to remove the source")] = False,
    show_all: Annotated[bool, typer.Option("--all", help="every simulation, finished and abandoned included")] = False,
    months: Annotated[int, typer.Option(help="delay after publication before the source can be removed")] = 2,
    as_json: Annotated[bool, typer.Option("--json", help="one JSON object per simulation")] = False,
):
    """Where each simulation stands, step by step, and what to do next.

    \b
    Default: one line per simulation that needs something now:   etb todo
    One simulation, every step with its date and evidence:        etb todo SIMU
    Steps: ✓ done  ▶ next  ⧗ running  † dead (no end record, no heartbeat)  ✗ failed or blocked
           – skipped (a later milestone was recorded)  … waiting (delay before rm SRC)  · not yet
    Under each simulation: the command to run next, with its own paths, ready to copy-paste (it uses
    $PROJECT, $DRS_ROOT, $VERSION, $DRS_SIMU from etb-env.sh; the QA tests are written out). A step is read from the
    milestones and from the commands recorded by tb / etb run; previews (--dry-run, esgdrs make tree,
    cmip7repack -x) do not make a step done, they move the command on to the real one. Warns when a milestone has no matching
    command in the log (e.g. 'linked' but no esgdrs --link run)."""
    runs = read_runs(log) if log.is_file() else []
    found = _simulations(log, runs)
    if simu:
        found.setdefault(simu, [])  # a new simulation: every step to do, step 1 with its command (the copy job)
    if not found:
        typer.echo(f"etb: no milestone in {log} yet (start with: etb copy SRC WORK)")
        return
    today = _today()
    infos = [steps_of(name, found[name], runs, log, months, today) for name in ([simu] if simu else sorted(found))]
    if not simu:
        wanted = {"current", "later", "done", "abandoned"} if show_all else {"later"} if later else {"current"}
        hidden = [i for i in infos if i["category"] not in wanted]
        infos = [i for i in infos if i["category"] in wanted]
    if as_json:
        for info in infos:
            typer.echo(json.dumps(info))
        return
    if simu:
        info = infos[0]
        since = f"   (last milestone {info['milestone']} {info['since']})" if info["milestone"] else ""
        typer.echo(f"{simu}{since}" + (f"   {info['reset']}" if info["reset"] else "")
                   + ("   ABANDONED" if info["category"] == "abandoned" else ""))
        for step in info["steps"]:
            typer.echo(f"  {SYMBOL[step['state']]} {step['step']} {step['name']:24} {step['date'] or '':10}  "
                       f"{step['detail']}".rstrip())
        # the report above, what to do below
        typer.echo("-" * max(40, min(shutil.get_terminal_size((100, 24)).columns, 160)))
        typer.echo(f"  -> {info['next']}")
        for line in _command_lines(info):
            typer.echo(f"     {line}")
        for warning in info["warnings"]:
            typer.echo(f"  warning: {warning}")
        return
    if not infos:
        typer.echo("nothing to do now" if not later else "nothing waiting")
    # one line per simulation: where it stands and what it waits for; the commands are in etb todo SIMU
    width = shutil.get_terminal_size((160, 24)).columns
    for info in infos:
        strip = "".join(SYMBOL[step["state"]] for step in info["steps"])
        warnings = f"[{len(info['warnings'])} warning{'s' if len(info['warnings']) > 1 else ''}] " if info["warnings"] else ""
        line = (f"{info['simu']:32} {strip}  {_status(info):9} {warnings}"
                f"{info['next'].removeprefix('IN PROGRESS — ')}")
        typer.echo(line if len(line) <= width else line[:width - 1] + "…")
    if infos:
        typer.echo("  details, commands and warnings: etb todo <SIMU>")
    waiting = sum(i["category"] == "later" for i in hidden)
    finished = sum(i["category"] in ("done", "abandoned") for i in hidden)
    if waiting or finished:
        typer.echo(f"(+ {waiting} waiting for the delay: etb todo --later; {finished} done or abandoned: "
                   "etb todo --all)")


@app.command("reopen")
def reopen_command(
    simu: Annotated[str, typer.Argument(help="simulation name, as used by etb copy", callback=_simu_name)],
    log: LogOption = DEFAULT_LOG,
    note: Annotated[str | None, typer.Option(help="why, e.g. the new version and what it fixes")] = None,
):
    """Start a simulation again from step 3, for a new version (e.g. a fix after publication, with
    apply --break-hardlinks). From now on, etb todo only counts what happens after this: QA, fix, repack,
    DRS, publication. copy, deduplicate and src-removed are kept."""
    if simu not in read_milestones(log):
        typer.echo(f"etb: {simu} has no milestone in {log}: nothing to reopen", err=True)
        raise typer.Exit(2)
    _milestone(log, simu, "reopened", note=note)
    typer.echo(f"{simu}: reopened; next: QA on $WORK (step 3)")


# ---------------------------------------------------------------- abandon, restart: cleaning up a simulation

def _run_dir(work: str, simu: str) -> Path:
    """$RUN by the workflow's convention: <work directory>/_runs/SIMU, next to WORK."""
    return Path(work).parent / "_runs" / simu


def _not_deletable(path: Path, simu: str, src: str | None) -> str | None:
    """Why this simulation directory must not be removed (or have files removed from it), or None."""
    if not path.is_absolute() or len(path.parts) < 4:
        return "the path is too short to be a simulation directory"
    if path.name != simu:
        return f"its name is not {simu}"
    if src and (path == Path(src) or Path(src).is_relative_to(path) or path.is_relative_to(Path(src))):
        return "it is, or contains, the source"
    return None


def _remove(paths: list[Path], simu: str, src: str | None) -> list[str]:
    """Remove these simulation directories, or entries directly inside one, after checking them all."""
    problems = [(p, why) for p in paths if (why := _not_deletable(p if p.name == simu else p.parent, simu, src))]
    for p, why in problems:
        typer.echo(f"etb: not removing {p}: {why}", err=True)
    if problems:
        raise typer.Exit(2)
    removed = []
    for p in paths:
        if not p.exists():
            typer.echo(f"  {p}: not there")
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        removed.append(str(p))
        typer.echo(f"  removed {p}")
    return removed


def _known(simu: str, log: Path) -> tuple[list[dict], dict]:
    runs = read_runs(log) if log.is_file() else []
    records = _simulations(log, runs).get(simu)
    if records is None:
        typer.echo(f"etb: {simu} has nothing recorded in {log}", err=True)
        raise typer.Exit(2)
    return records, steps_of(simu, records, runs, log, 2, _today())


DeleteOption = Annotated[bool, typer.Option("--delete", help="also remove the files (see above); never SRC")]
RunOption = Annotated[Path | None, typer.Option("--run", help="the simulation's RUN directory; default: "
                                                              "<work dir>/_runs/SIMU")]


@app.command("abandon")
def abandon_command(
    simu: Annotated[str, typer.Argument(help="simulation name, as used by etb copy", callback=_simu_name)],
    log: LogOption = DEFAULT_LOG,
    note: Annotated[str | None, typer.Option(help="why, e.g. wrong simulation, broken time axis")] = None,
    delete: DeleteOption = False,
    run_dir: RunOption = None,
):
    """Drop a simulation (e.g. the wrong one, or one that must not be published): etb todo no longer
    lists it (etb todo --all still does). With --delete, its WORK and RUN directories are removed too.
    SRC is never touched. --delete is refused once the simulation was linked into the DRS."""
    records, info = _known(simu, log)
    work = info["work"]
    paths = [Path(work), run_dir or _run_dir(work, simu)] if work else []
    removed = []
    if delete:
        if any(r["milestone"] == "linked" for r in records):
            typer.echo(f"etb: {simu} was linked into the DRS: remove its DRS version first; nothing removed",
                       err=True)
            raise typer.Exit(2)
        if not paths:
            typer.echo(f"etb: {simu} has no WORK recorded (no copied milestone): nothing to remove", err=True)
        removed = _remove(paths, simu, info["src"])
    _milestone(log, simu, "abandoned", note=note, removed=removed)
    typer.echo(f"{simu}: abandoned (etb todo --all still shows it)")
    if not delete and paths:
        typer.echo(f"  its files are still there: etb abandon {simu} --delete, or rm -r {' '.join(map(str, paths))}")


@app.command("restart")
def restart_command(
    simu: Annotated[str, typer.Argument(help="simulation name, as used by etb copy", callback=_simu_name)],
    from_step: Annotated[int, typer.Option("--from", help="1: the copy; 3: QA; 5: repack; 6: DRS; 7: final QA; 8: mapfiles")],
    log: LogOption = DEFAULT_LOG,
    note: Annotated[str | None, typer.Option(help="why")] = None,
    delete: DeleteOption = False,
    run_dir: RunOption = None,
):
    """Start a simulation again; etb todo only counts what happens from now on.

    \b
    --from 1  from the copy. Steps 2-5 change WORK in place, so going back means a fresh copy.
              With --delete, WORK and RUN are removed; then run etb copy SRC WORK again.
    --from 3  from QA, keeping the copy and the deduplication. With --delete, the QA iterations are
              removed from RUN (qa_*, fixplan_*, fixlog*). WORK is kept: fixes already applied stay.
    --from 5|6|7|8  from the repack, the DRS, the final QA or the mapfiles, keeping the steps before (a repack to
              redo, a DRS made too early...). What the later steps left on disk is not removed here: etb todo
              gives the commands first (remove the DRS of this simulation, set qa_final and the mapfiles aside),
              until each step is redone.
    SRC is never touched. --from 1 or 3 is refused once the simulation is linked into the DRS (--from 5 or 6:
    the DRS is removed first). Refused once published: unpublish it on ESGF first, then etb reopen."""
    if from_step not in (1, 3, 5, 6, 7, 8):
        typer.echo("etb: --from is 1 (copy), 3 (QA), 5 (repack), 6 (DRS), 7 (final QA) or 8 (mapfiles)", err=True)
        raise typer.Exit(2)
    if delete and from_step >= 5:
        typer.echo("etb: --delete is for --from 1 or 3; from step 5 on, etb todo gives the commands to undo", err=True)
        raise typer.Exit(2)
    records, info = _known(simu, log)
    steps = {s["step"]: s for s in info["steps"]}
    if steps[10]["state"] == "done":
        typer.echo(f"etb: {simu} is published: unpublish it on ESGF first, then etb reopen {simu}", err=True)
        raise typer.Exit(2)
    if steps[6]["state"] == "done" and from_step < 5:
        typer.echo(f"etb: {simu} is linked into the DRS: --from 5 or 6 (the DRS is removed first), or etb reopen "
                   f"{simu} for a new version", err=True)
        raise typer.Exit(2)
    if from_step == 1 and steps[11]["state"] == "done":
        typer.echo(f"etb: the source of {simu} was removed: nothing to copy again", err=True)
        raise typer.Exit(2)
    if from_step == 3 and steps[4]["state"] == "done" and steps[4]["detail"] != "not needed":
        typer.echo(f"etb: warning: fixes already applied to WORK are kept; to undo them: etb restart {simu} "
                   "--from 1", err=True)
    work = info["work"]
    removed = []
    if delete and work:
        run = run_dir or _run_dir(work, simu)
        if from_step == 1:
            if any(r["milestone"] == "linked" for r in records):
                typer.echo(f"etb: {simu} was linked into the DRS once: remove its DRS version first; "
                           "nothing removed", err=True)
                raise typer.Exit(2)
            removed = _remove([Path(work), run], simu, info["src"])
        else:
            iterations = sorted(p for pattern in ("qa_*", "fixplan_*", "fixlog*") for p in run.glob(pattern))
            removed = _remove(iterations, simu, info["src"])
    _milestone(log, simu, "restarted", from_step=from_step, note=note, removed=removed)
    if from_step == 1:
        typer.echo(f"{simu}: restarted from the copy; next: etb copy {info['src'] or '$SRC'} {work or '$WORK'}")
    elif from_step == 3:
        typer.echo(f"{simu}: restarted from QA; next: QA iteration 1 on {work or '$WORK'} (step 3)")
    else:
        typer.echo(f"{simu}: restarted from step {from_step} ({STEPS[from_step - 1]}); next: etb todo {simu} "
                   "(first what to undo, then the command)")


if __name__ == "__main__":
    app()
