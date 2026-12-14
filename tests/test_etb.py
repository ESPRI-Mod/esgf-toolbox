"""Unit tests for toolbox/etb.py, run on the host: make unit."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

TOOLBOX = Path(__file__).resolve().parents[1] / "toolbox"
sys.path.insert(0, str(TOOLBOX))
import etb  # noqa: E402
import versions  # noqa: E402

runner = CliRunner()


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    path = tmp_path / "VERSIONS.json"
    path.write_text(json.dumps({"build_id": "abc123def456", "build": {"variant": "slim", "commit": "c0ffee",
                                                                      "date": "2026-11-12T00:00:00Z"}}))
    monkeypatch.setattr(versions, "MANIFEST", path)
    return path


def records(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def run(log, *command, note=None):
    args = ["run", "--log", str(log)] + (["--note", note] if note else []) + ["--", *command]
    return runner.invoke(etb.app, args)


# --- etb run ---

def test_run_records_start_and_end_and_keeps_the_exit_code(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    result = run(log, "sh", "-c", "exit 3", note="first try")
    assert result.exit_code == 3
    start, end = records(log)
    assert start["event"] == "start" and end["event"] == "end" and start["run_id"] == end["run_id"]
    assert start["argv"] == ["sh", "-c", "exit 3"] and start["note"] == "first try"
    assert start["cwd"] == os.getcwd() and start["uid"] == os.getuid() and start["host"]
    assert start["image"] == {"build_id": "abc123def456", "variant": "slim", "commit": "c0ffee",
                              "date": "2026-11-12T00:00:00Z"}
    assert end["status"] == "nonzero" and end["exit_code"] == 3 and end["duration_seconds"] >= 0


def test_successful_run(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    assert run(log, "true").exit_code == 0
    assert records(log)[-1]["status"] == "ok"


def test_options_after_the_command_belong_to_the_command(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    out = tmp_path / "out.txt"
    assert run(log, "sh", "-c", f'echo "$@" > {out}', "sh", "--log", "--note").exit_code == 0
    assert out.read_text().strip() == "--log --note"


def test_the_command_sees_the_run_id(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    out = tmp_path / "id.txt"
    run(log, "sh", "-c", f"echo $ETB_RUN_ID > {out}")
    assert out.read_text().strip() == records(log)[0]["run_id"]


def test_provider_of_a_console_command():
    assert etb._provider(str(Path(sys.prefix) / "bin" / "pytest"))["package"] == "pytest"
    assert etb._provider("sh") is None


def test_missing_command_is_recorded_and_exits_127(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    result = run(log, "no-such-command-anywhere")
    assert result.exit_code == 127
    assert records(log)[-1]["status"] == "not_started"


def test_unwritable_log_runs_nothing(tmp_path, manifest):
    marker = tmp_path / "ran"
    result = run(tmp_path / "missing-dir" / "runs.jsonl", "touch", str(marker))
    assert result.exit_code == 2 and "Nothing was run" in result.output
    assert not marker.exists()


def test_works_without_a_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(versions, "MANIFEST", tmp_path / "absent.json")
    log = tmp_path / "runs.jsonl"
    assert run(log, "true").exit_code == 0
    assert records(log)[0]["image"] is None


def test_log_path_from_environment(tmp_path, manifest, monkeypatch):
    log = tmp_path / "from-env.jsonl"
    monkeypatch.setenv("ETB_LOG", str(log))
    assert runner.invoke(etb.app, ["run", "--", "true"]).exit_code == 0
    assert log.is_file()


def test_sigterm_is_forwarded_and_the_run_still_gets_an_end_record(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    proc = subprocess.Popen([sys.executable, str(TOOLBOX / "etb.py"), "run", "--log", str(log), "--",
                             "sleep", "30"], env={**os.environ, "ESGF_TOOLBOX_MANIFEST": str(manifest)})
    for _ in range(50):  # wait for the start record
        if log.is_file() and log.read_text():
            break
        time.sleep(0.1)
    time.sleep(0.2)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 128 + signal.SIGTERM
    end = records(log)[-1]
    assert end["event"] == "end" and end["status"] == "killed" and end["exit_code"] == 128 + signal.SIGTERM


# --- etb log ---

def test_log_merges_runs_and_flags_runs_without_end(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    run(log, "true")
    run(log, "sh", "-c", "exit 1")
    with log.open("a") as out:  # a run killed without notice (SIGKILL): start only
        out.write(json.dumps({"run_id": "deadbeef0000", "time": "2026-11-12T00:00:00Z", "event": "start",
                              "argv": ["esgqa", "/data"]}) + "\n")
    result = runner.invoke(etb.app, ["log", "--log", str(log), "--json"])
    runs = [json.loads(line) for line in result.output.splitlines()]
    assert [r["status"] for r in runs] == ["ok", "nonzero", "no_end_record"]
    assert "start" in runs[0] and "end" in runs[0] and "event" not in runs[0]

    text = runner.invoke(etb.app, ["log", "--log", str(log), "--last", "2"]).output.splitlines()
    assert len(text) == 2 and "exit 1" in text[0] and "no_end_record" in text[1] and "esgqa /data" in text[1]


def test_log_without_file_exits_1(tmp_path):
    result = runner.invoke(etb.app, ["log", "--log", str(tmp_path / "none.jsonl")])
    assert result.exit_code == 1


# --- etb versions ---

def test_versions_delegates_to_the_manifest(manifest, monkeypatch):
    calls = []
    monkeypatch.setattr(versions, "main", lambda argv: calls.append(argv) or 0)
    for args in ([], ["--json"], ["--live"]):
        assert runner.invoke(etb.app, ["versions", *args]).exit_code == 0
    assert calls == [[], ["--json"], ["--live"]]


# --- etb copy / done / todo (workflow milestones) ---

def simulation(root):
    """A small simulation tree with ATM/SRF folders, a nested file and a symlink."""
    for rel, content in (("ATM/Output/ta.nc", b"a" * 10), ("SRF/Output/snc.nc", b"s" * 20), ("readme.txt", b"r")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(content)
    (root / "link.nc").symlink_to(root / "ATM/Output/ta.nc")
    return root


def milestones(log):
    return [r for r in records(log) if r["event"] == "milestone"]


def test_copy_copies_the_tree_and_records_copied(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    result = runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    assert result.exit_code == 0, result.output
    assert (work / "ATM/Output/ta.nc").read_bytes() == b"a" * 10 and (work / "readme.txt").exists()
    assert not (work / "link.nc").exists() and "1 symlink(s) skipped" in result.output
    assert not list(work.rglob(".*etb-partial"))
    assert "3 file(s) to copy" in result.output and "100.0%" in result.output and "3/3 files" in result.output
    (m,) = milestones(log)
    assert m["simu"] == "SIM01" and m["milestone"] == "copied" and m["src"] == str(src.resolve())
    assert m["files"] == 3 and m["bytes"] == 31 and m["image"]["build_id"] == "abc123def456"


def test_copy_again_keeps_what_is_there_and_says_it_was_done(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    (work / "readme.txt").unlink()
    result = runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    assert result.exit_code == 0 and "was already copied on" in result.output
    assert "copied 1 file(s), 2 already there" in result.output and (work / "readme.txt").exists()


def test_copy_reports_a_different_file_and_records_nothing(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    (work / "ATM/Output").mkdir(parents=True)
    (work / "ATM/Output/ta.nc").write_bytes(b"truncated")
    result = runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    assert result.exit_code == 1 and "different size in WORK, left alone: ATM/Output/ta.nc" in result.output
    assert (work / "ATM/Output/ta.nc").read_bytes() == b"truncated"
    assert not log.exists() or not milestones(log)


def test_copy_dry_run_copies_nothing(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    result = runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log), "--dry-run"])
    assert result.exit_code == 0 and "would copy 3 file(s)" in result.output
    assert not work.exists() and not log.exists()


def test_copy_refuses_nested_directories(tmp_path, manifest):
    src = simulation(tmp_path / "src")
    result = runner.invoke(etb.app, ["copy", str(src), str(src / "copy"), "--log", str(tmp_path / "l.jsonl")])
    assert result.exit_code == 2 and "must not contain each other" in result.output


def test_done_records_milestones_and_warns_about_skipped_ones(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    result = runner.invoke(etb.app, ["done", "SIM01", "linked", "--log", str(log), "--note", "v20261113"])
    assert result.exit_code == 0 and "no copied, fixed milestone yet" in result.output
    (m,) = milestones(log)
    assert m["milestone"] == "linked" and m["note"] == "v20261113"


def test_done_rejects_unknown_milestones_and_copied(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    for name in ("publishd", "copied"):
        assert runner.invoke(etb.app, ["done", "SIM01", name, "--log", str(log)]).exit_code == 2
    assert not log.exists()


def milestone_line(log, simu, milestone, day, **extra):
    with log.open("a") as out:
        out.write(json.dumps({"event": "milestone", "time": f"{day}T10:00:00+00:00", "simu": simu,
                              "milestone": milestone, "user": "op", **extra}) + "\n")


def test_todo_shows_each_simulation_and_the_source_removal_date(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/ccc/work/src/SIM01")
    milestone_line(log, "SIM01", "fixed", "2026-11-05")
    milestone_line(log, "SIM01", "linked", "2026-11-06")
    milestone_line(log, "SIM01", "published", "2026-11-10")
    milestone_line(log, "SIM02", "copied", "2026-11-12", src="/ccc/work/src/SIM02")
    milestone_line(log, "SIM03", "published", "2026-08-31")
    monkeypatch.setattr(etb, "_today", lambda: etb.date(2026, 11, 13))

    def lines(*args):  # warning lines are indented (no commands in this log)
        output = runner.invoke(etb.app, ["todo", "--log", str(log), *args]).output
        return [line for line in output.splitlines() if not line.startswith(" ")]
    out = lines()  # what needs something now: SIM01 waits for the delay, so it is not listed
    assert len(out) == 3 and "1 waiting for the delay" in out[2]
    assert "SIM02" in out[0] and "step 2 deduplicate" in out[0]
    assert "SIM03" in out[1] and "removed since 2026-10-31" in out[1]   # Aug 31 + 2 months: end of October
    (waiting,) = lines("--later")
    assert "SIM01" in waiting and "from 2027-01-10 (in 58 days)" in waiting
    assert len(lines("--all")) == 3
    info = json.loads(runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log), "--json"]).output)
    assert info["src_removable_from"] == "2027-01-10" and info["src"] == "/ccc/work/src/SIM01"


def test_todo_with_nothing_recorded(tmp_path):
    log = tmp_path / "runs.jsonl"
    assert "no milestone" in runner.invoke(etb.app, ["todo", "--log", str(log)]).output
    milestone_line(log, "SIM01", "copied", "2026-11-01")
    output = runner.invoke(etb.app, ["todo", "SIM09", "--log", str(log)]).output
    assert "▶ 1 copy" in output and "tb etb copy $SRC $WORK --only $COPY_ONLY" in output


def test_todo_new_simulation_suggests_the_copy_job(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"   # not even created yet
    monkeypatch.setenv("ETB_JOB_COPY", "SIMU={simu} ccc_msub -r dsync-{simu} copy-dsync.sh")
    output = runner.invoke(etb.app, ["todo", "SIM09", "--log", str(log)]).output
    assert "     SIMU=SIM09 ccc_msub -r dsync-SIM09 copy-dsync.sh\n" in output


def test_run_log_ignores_milestones(tmp_path, manifest):
    log = tmp_path / "runs.jsonl"
    run(log, "true")
    milestone_line(log, "SIM01", "copied", "2026-11-01")
    runs = [json.loads(line) for line in runner.invoke(etb.app, ["log", "--log", str(log), "--json"]).output.splitlines()]
    assert len(runs) == 1 and runs[0]["status"] == "ok"


def test_user_comes_from_etb_user_when_set(tmp_path, manifest, monkeypatch):
    monkeypatch.setenv("ETB_USER", "ltroussellier")
    log = tmp_path / "runs.jsonl"
    runner.invoke(etb.app, ["done", "SIM01", "fixed", "--log", str(log)])
    run(log, "true")
    assert {r["user"] for r in records(log) if "user" in r} == {"ltroussellier"}


def run_line(log, day, argv, exit_code=0, run_id=None):
    run_id = run_id or f"r{abs(hash((day, tuple(argv)))) % 10**10:010d}"
    with log.open("a") as out:
        out.write(json.dumps({"run_id": run_id, "time": f"{day}T09:00:00+00:00", "event": "start", "argv": argv}) + "\n")
        out.write(json.dumps({"run_id": run_id, "time": f"{day}T09:30:00+00:00", "event": "end",
                              "status": "ok" if exit_code == 0 else "nonzero", "exit_code": exit_code}) + "\n")


def todo_json(log, simu):
    return json.loads(runner.invoke(etb.app, ["todo", simu, "--log", str(log), "--json"]).output)


def test_todo_has_no_warning_when_each_milestone_has_its_command(tmp_path):
    log, work = tmp_path / "runs.jsonl", "/ccc/work/cmip7/work/SIM01"
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/ccc/src/SIM01", work=work)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "apply", "p.json", "--only-under", work])
    milestone_line(log, "SIM01", "fixed", "2026-11-03")
    run_line(log, "2026-11-04", ["/app/.venv/bin/esgdrs", "make", "upgrade", "-p", "cmip7", "--link", work])
    milestone_line(log, "SIM01", "linked", "2026-11-05")
    run_line(log, "2026-11-06", ["esgmapfile", "make", "-p", "cmip7", "--directory", "/ccc/drs/MIP-DRS7"])
    milestone_line(log, "SIM01", "published", "2026-11-07")
    assert todo_json(log, "SIM01")["warnings"] == []


def test_todo_warns_about_milestones_without_their_command(tmp_path):
    log, work = tmp_path / "runs.jsonl", "/ccc/work/cmip7/work/SIM01"
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/ccc/src/SIM01", work=work)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "apply", "p.json", "--only-under", work, "--dry-run"])  # dry run
    milestone_line(log, "SIM01", "fixed", "2026-11-03")
    run_line(log, "2026-11-04", ["esgdrs", "make", "upgrade", "-p", "cmip7", work])                       # no --link
    run_line(log, "2026-11-04", ["esgdrs", "make", "upgrade", "-p", "cmip7", "--link", "/other/SIM02"])   # other simu
    milestone_line(log, "SIM01", "linked", "2026-11-05")
    run_line(log, "2026-11-06", ["esgmapfile", "make", "-p", "cmip7"], exit_code=1)                       # failed
    milestone_line(log, "SIM01", "published", "2026-11-07")
    run_line(log, "2026-11-08", ["esgmapfile", "make", "-p", "cmip7"])                                     # too late
    assert todo_json(log, "SIM01")["warnings"] == [
        f"fixed without a successful esgf-fix-tool apply on {work} in the log",
        f"linked without a successful esgdrs make upgrade --link on {work} in the log",
        "published without a successful esgmapfile make in the log",
    ]
    text = runner.invoke(etb.app, ["todo", "--log", str(log), "--all"]).output
    assert "[3 warnings]" in text and "warning:" not in text   # the warnings themselves: etb todo SIM01


def test_todo_warnings_end_to_end_with_etb_run(tmp_path, manifest):
    """etb run records the commands; a fake esgdrs stands for the real one."""
    log, work = tmp_path / "runs.jsonl", tmp_path / "work" / "SIM01"
    src = simulation(tmp_path / "src")
    runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    runner.invoke(etb.app, ["done", "SIM01", "fixed", "--log", str(log)])
    bin_dir = tmp_path / "bin"; bin_dir.mkdir()
    (bin_dir / "esgdrs").write_text("#!/bin/sh\nexit 0\n"); (bin_dir / "esgdrs").chmod(0o755)
    run(log, str(bin_dir / "esgdrs"), "make", "upgrade", "-p", "cmip7", "--link", str(work))
    runner.invoke(etb.app, ["done", "SIM01", "linked", "--log", str(log)])
    assert todo_json(log, "SIM01")["warnings"] == [
        f"fixed without a successful esgf-fix-tool apply on {work.resolve()} in the log"]


# --- etb todo, step by step ---

WORK = "/data/work/SIM01"
RUN_DIR = "/data/work/_runs/SIM01"
VARIANT = "/drs/MIP-DRS7/CMIP7/CMIP/IPSL/IPSL-CM7A/piControl/r1i1p1f1"   # a variant folder of $DRS_SIMU


def mapfile_loop(*variants, log_dir=RUN_DIR):
    """The step-8 command as recorded: the loop over the variant folders, $PROJECT and the log folder expanded."""
    return ["sh", "-c", etb.MAPFILE_LOOP, "_", "cmip7", log_dir, "8", *variants]


STAC_COMMAND = (f"tb map2stac {WORK}/Mapfiles --data-node $ESGF_DATA_NODE --data-root $DRS_ROOT=$ESGF_DATA_ROOT "
                f"--esgvoc-schema -o {RUN_DIR}/stac")


def copied(log, day="2026-11-01"):
    milestone_line(log, "SIM01", "copied", day, src="/data/src/SIM01", work=WORK, files=3)


def steps(log, simu="SIM01"):
    info = todo_json(log, simu)
    return info, {s["step"]: s for s in info["steps"]}


def test_todo_follows_the_qa_fix_loop_and_ignores_previews(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK, "--dry-run"])
    info, s = steps(log)
    assert s[1]["state"] == "done" and s[2]["state"] == "next" and info["current"] == 2   # a dry run is a preview
    assert info["command"] == f"tb esgf-fix-tool deduplicate {WORK} --only-under {WORK} --fixlog {RUN_DIR}/deduplicate.jsonl"
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-t", "cf:1.11", "-o", f"{RUN_DIR}/qa_1", WORK])
    info, s = steps(log)
    assert s[2]["state"] == "done" and s[3]["state"] == "next" and "now classify" in s[3]["detail"]
    assert info["command"] == f"tb esgf-fix-tool classify {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json"
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/qa_result_x.json"], exit_code=10)
    info, s = steps(log)
    assert s[3]["state"] == "done" and s[4]["state"] == "next"
    assert info["command"] == f"tb esgf-fix-tool plan {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json -o {RUN_DIR}/fixplan_1.json"
    run_line(log, "2026-11-04", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/qa_result_x.json", "-o", "p.json"])
    info, s = steps(log)
    assert s[4]["state"] == "next" and "--dry-run" in info["command"] and info["command"].startswith(
        f"tb esgf-fix-tool apply p.json --only-under {WORK} --workers 8")
    run_line(log, "2026-11-04", ["esgf-fix-tool", "apply", "p.json", "--only-under", WORK, "--dry-run"])
    info, s = steps(log)
    assert "dry run done" in s[4]["detail"] and info["command"].endswith(f"--fixlog {RUN_DIR}/fixlog.jsonl")
    run_line(log, "2026-11-05", ["esgf-fix-tool", "apply", "p.json", "--only-under", WORK])
    info, s = steps(log)
    assert s[4]["state"] == "done" and s[3]["state"] == "next"
    assert info["command"] == f"tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -o {RUN_DIR}/qa_2 {WORK}"
    run_line(log, "2026-11-06", ["esgqa", "-o", f"{RUN_DIR}/qa_2", WORK])
    assert todo_json(log, "SIM01")["command"].endswith(f"--previous {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json")
    run_line(log, "2026-11-06", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_2/qa_result_y.json"])
    info, s = steps(log)
    assert s[3]["detail"] == "iteration 2: classify exit 0 (clean)" and s[4]["state"] == "done"
    assert info["current"] == 5 and info["category"] == "current"
    assert "cmip7repack -x -z 2' _ " + WORK in info["command"]
    run_line(log, "2026-11-07", ["sh", "-c", "find $1 | xargs -0 cmip7repack -x", "_", WORK])  # preview
    info, s = steps(log)
    assert s[5]["state"] == "next" and "cmip7repack -o -z 2' _ " + WORK in info["command"]
    run_line(log, "2026-11-07", ["sh", "-c", "find $1 | xargs -0 cmip7repack -o", "_", WORK])
    info, s = steps(log)   # repacked: the packing check before the milestone
    assert "now check the packing" in s[5]["detail"] and "check_cmip7_packing" in info["command"]
    run_line(log, "2026-11-08", ["sh", "-c", "find $1 | ... check_cmip7_packing ...", "_", WORK, f"{RUN_DIR}/repack-check.failed"])
    assert todo_json(log, "SIM01")["command"] == "tb etb done SIM01 fixed"


def test_the_real_repack_as_a_job_when_the_site_has_one(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_REPACK", "SIMU={simu} ccc_msub /s/repack-job.sh")
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"])
    info, _ = steps(log)
    assert info["current"] == 5 and "cmip7repack -x -z 2' _ " + WORK in info["command"]  # the preview stays light
    run_line(log, "2026-11-04", ["sh", "-c", "find $1 | xargs -0 cmip7repack -x", "_", WORK])
    assert todo_json(log, "SIM01")["command"] == "SIMU=SIM01 ccc_msub /s/repack-job.sh"
    real = ["sh", "-c", "find $1 | xargs -0 -n 20 -P $2 cmip7repack -o", "_", WORK, "16"]
    run_line(log, "2026-11-05", real, exit_code=1)  # some files failed: the job again
    info, s = steps(log)
    assert s[5]["state"] == "failed" and info["command"] == "SIMU=SIM01 ccc_msub /s/repack-job.sh"
    run_line(log, "2026-11-06", real)
    assert todo_json(log, "SIM01")["command"] == "CHECK=1 SIMU=SIM01 ccc_msub /s/repack-job.sh"
    run_line(log, "2026-11-07", ["sh", "-c", "... check_cmip7_packing ...", "_", f"{RUN_DIR}/repack-check.list", "16"])
    assert todo_json(log, "SIM01")["command"] == "tb etb done SIM01 fixed"



def repack_shard(log, day, k, total, *, preview=False, run_id, exit_code=0, ended=True, heartbeat_age=None):
    """One shard of repack-job.sh as recorded: sh -c 'xargs ... cmip7repack "$3" < "$1"' _ LIST CORES -o|-x"""
    lst = f"{RUN_DIR}/repack{'-x' if preview else ''}.list.shard-{k}of{total}"
    argv = ["sh", "-c", 'xargs -d "\\n" -n 1 -P "$2" cmip7repack "$3" < "$1"', "_", lst, "16",
            "-x" if preview else "-o"]
    if ended:
        run_line(log, day, argv, exit_code=exit_code, run_id=run_id)
    else:
        unfinished_run(log, argv, run_id, heartbeat_age=heartbeat_age)


def clean_qa(log, monkeypatch):
    monkeypatch.setenv("ETB_JOB_REPACK", "SIMU={simu} ccc_msub /s/repack-job.sh")
    monkeypatch.setenv("ETB_JOB_REPACK_SHARDS", "SIMU={simu} SHARDS=auto bash /s/repack-job.sh")
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"])


def test_the_repack_preview_and_real_run_over_shards(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    clean_qa(log, monkeypatch)
    info, s = steps(log)
    assert "preview first (-x), as jobs" in s[5]["detail"]
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"
    repack_shard(log, "2026-11-04", 1, 2, preview=True, run_id="x1")
    repack_shard(log, "2026-11-04", 2, 2, preview=True, run_id="x2", ended=False, heartbeat_age=10)
    info, s = steps(log)
    assert s[5]["state"] == "running" and "cmip7repack preview (-x), shard 2/2 running" in s[5]["detail"]
    repack_shard(log, "2026-11-04", 2, 2, preview=True, run_id="x2b")
    info, s = steps(log)
    assert "preview done: now for real" in s[5]["detail"]
    assert info["command"] == "SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"
    repack_shard(log, "2026-11-05", 1, 2, run_id="o1")
    info, s = steps(log)   # shard 2 not run yet: the milestone must wait
    assert s[5]["state"] == "next" and "shard 2/2 still to run" in s[5]["detail"]
    assert info["command"] == "SHARD=2/2 RESUME=1 SIMU=SIM01 ccc_msub /s/repack-job.sh"
    repack_shard(log, "2026-11-05", 2, 2, run_id="o2", exit_code=1)   # some files failed
    info, s = steps(log)
    assert s[5]["state"] == "failed" and "shard 2/2 exit 1" in s[5]["detail"]
    assert info["command"] == "SHARD=2/2 RESUME=1 SIMU=SIM01 ccc_msub /s/repack-job.sh"
    repack_shard(log, "2026-11-06", 2, 2, run_id="o2b")
    info, s = steps(log)
    assert "repacked (2 shards): now check the packing" in s[5]["detail"]
    assert info["command"] == "CHECK=1 SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"



def check_shard(log, day, k, total, *, run_id, exit_code=0):
    """One shard of repack-job.sh CHECK=1 as recorded: check_cmip7_packing on each file of its list."""
    argv = ["sh", "-c", 'list=$1 cores=$2 one=$3 failed=$4; ... sh -c "$one" "$failed" < "$list"; test ! -s "$failed"', "_",
            f"{RUN_DIR}/repack-check.list.shard-{k}of{total}", "16",
            'check_cmip7_packing "$1" > /dev/null 2>&1 || echo "$1" >> "$0"', f"{RUN_DIR}/repack-check.failed.shard-{k}of{total}"]
    run_line(log, day, argv, exit_code=exit_code, run_id=run_id)


def test_the_repack_is_checked_and_the_unpacked_files_repacked_again(tmp_path, monkeypatch):
    """scen7-h: files in the DRS that were never repacked; the check catches them before the DRS."""
    log = tmp_path / "runs.jsonl"
    clean_qa(log, monkeypatch)
    repack_shard(log, "2026-11-05", 1, 1, run_id="o1")
    info, s = steps(log)
    assert "repacked (1 shards): now check the packing" in s[5]["detail"]
    check_shard(log, "2026-11-06", 1, 2, run_id="c1", exit_code=1)               # files not packed
    info, s = steps(log)
    assert s[5]["state"] == "next" and "packing check, shard 2/2 still to run" in s[5]["detail"]
    check_shard(log, "2026-11-06", 2, 2, run_id="c2")
    info, s = steps(log)
    assert s[5]["state"] == "failed" and "not packed" in s[5]["detail"] and "repack them again" in s[5]["detail"]
    assert info["command"] == "AGAIN=1 SIMU=SIM01 ccc_msub /s/repack-job.sh"
    assert "repack-check.failed* | xargs" in info["alternative"]
    run_line(log, "2026-11-07", ["sh", "-c", 'list=$1 ...; xargs ... cmip7repack "$option" "$@" < "$list"', "_",
                                 f"{RUN_DIR}/repack-again.list", "16", "-o", "-z", "2"], run_id="a1")
    info, s = steps(log)
    assert "repacked: now check the packing" in s[5]["detail"]                   # checked again
    check_shard(log, "2026-11-08", 1, 1, run_id="c3")
    info, s = steps(log)
    assert "packing checked (every file packed): record the milestone" in s[5]["detail"]
    assert info["command"] == "tb etb done SIM01 fixed"

def test_a_killed_repack_preview_shard_is_run_again(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    clean_qa(log, monkeypatch)
    repack_shard(log, "2026-11-04", 1, 3, preview=True, run_id="x1", ended=False, heartbeat_age=3600)
    repack_shard(log, "2026-11-04", 2, 3, preview=True, run_id="x2")
    info, s = steps(log)
    assert s[5]["state"] == "dead" and "shard 1/3 stopped" in s[5]["detail"]
    assert info["command"] == "DRYRUN=1 SHARD=1/3 SIMU=SIM01 ccc_msub /s/repack-job.sh"


JOBS = {"ETB_JOB_QA": "SIMU={simu} ccc_msub /s/qa-job.sh", "ETB_JOB_APPLY": "SIMU={simu} ccc_msub /s/apply-job.sh",
        "ETB_JOB_APPLY_SHARDS": "SIMU={simu} SHARDS=auto bash /s/apply-job.sh",
        "ETB_JOB_REPACK": "SIMU={simu} ccc_msub /s/repack-job.sh",
        "ETB_JOB_REPACK_SHARDS": "SIMU={simu} SHARDS=auto bash /s/repack-job.sh"}


def test_each_job_comes_with_the_same_step_without_a_job(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    info = todo_json(log, "SIM01")
    assert info["command"] == "SIMU=SIM01 ccc_msub /s/qa-job.sh"
    assert info["alternative"] == (f"tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -o {RUN_DIR}/qa_1 {WORK} && "
                                   f"tb esgf-fix-tool classify {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json")
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    info = todo_json(log, "SIM01")
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"
    assert info["alternative"] == (
        f"tb esgf-fix-tool plan {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json -o {RUN_DIR}/fixplan_1.json && "
        f"tb esgf-fix-tool apply {RUN_DIR}/fixplan_1.json --only-under {WORK} --workers 8 --dry-run "
        f"--fixlog {RUN_DIR}/fixlog.dry-run.jsonl")
    assert not info["go_on"]
    lines = [line.strip() for line in runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output.splitlines()]
    # each command under its title, the usual one last
    assert lines[-4:] == ["without a job (a short step, on the login node):", info["alternative"],
                          "next, if everything is normal:", info["command"]]


def test_a_blocked_qa_offers_to_go_on(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_3", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_3/r.json"], exit_code=20)
    info, s = steps(log)
    assert s[3]["state"] == "failed"
    assert info["go_on"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"
    lines = [line.strip() for line in runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output.splitlines()]
    # going on first, the same step without a job second, the next command last
    assert lines[-6:] == ["if you decide to go on (your call):", "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh",
                          "without a job (a short step, on the login node):", info["alternative"],
                          "next, if everything is normal:", info["command"]]
    # once going on: the preview recorded, the QA still ✗, the real repack next
    run_line(log, "2026-11-04", ["sh", "-c", "find $1 | xargs -0 cmip7repack -x", "_", WORK])
    info, s = steps(log)
    assert s[3]["state"] == "failed" and info["current"] == 5 and not info["go_on"]
    assert info["command"] == "SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"
    assert info["alternative"].startswith("tb sh -c 'find")


def test_a_running_step_gets_no_suggestion_at_all(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log)
    # a blocked QA (exit 20) whose known fixes are being applied: no "go on", no command, IN PROGRESS
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    shard_run(log, tmp_path, plan, 1, 2, ["/f0.nc"], run_id="s1", ended=False, heartbeat_age=10)
    info, s = steps(log)
    assert s[4]["state"] == "running" and info["next"].startswith("IN PROGRESS — step 4 fix: apply")
    assert not info["command"] and not info["alternative"] and not info["go_on"]
    output = runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output
    assert "IN PROGRESS" in output and "go on" not in output and "repack-job" not in output


def test_a_line_separates_the_report_from_what_to_do(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    lines = runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output.splitlines()
    arrow = next(i for i, line in enumerate(lines) if line.startswith("  -> "))
    assert set(lines[arrow - 1]) == {"-"} and len(lines[arrow - 1]) >= 40
    assert lines[arrow - 2].lstrip().startswith(("·", "✓", "▶")) and "11 rm SRC" in lines[arrow - 2]


def test_a_dry_run_that_would_change_nothing_asks_for_a_decision(tmp_path, monkeypatch):
    """amip iteration 4: every known fix refused on its files; applying would change nothing."""
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    fixlog = tmp_path / "fixlog.dry-run.jsonl"
    reasons = ["Unreviewed climatological time semantics"] * 2 + ["Unreviewed cell_methods for temperature ta: 'x'"]
    records = [{"etb_run_id": "d1", "file": f"/f{i}.nc", "status": "failed", "dry_run": True,
                "error": {"message": m}} for i, m in enumerate(reasons)]
    records.append({"etb_run_id": "d1", "file": "/f3.nc", "status": "done", "dry_run": True,
                    "steps": [{"changed": False}]})
    fixlog.write_text("".join(json.dumps(r) + "\n" for r in records))
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(fixlog)], exit_code=1, run_id="d1")
    info, s = steps(log)
    assert s[4]["state"] == "failed"
    assert s[4]["detail"] == ("fix iteration 1: dry run done, nothing would change — 4 files: would change 0 · "
                              "nothing to change 1 · refused 3 (2 Unreviewed climatological time semantics · "
                              "1 Unreviewed cell_methods for temperature ta): a decision or a rule is needed")
    assert info["command"] == f"tb esgf-fix-tool classify {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json --show 30"
    assert "apply-job" not in info["command"] and not info["alternative"]


def test_an_empty_plan_stops_the_qa_fix_loop(tmp_path, monkeypatch):
    """FT-1pctCO2 iteration 5: classify exit 20, the plan has 0 files: no dry run, no apply, no new QA."""
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    look = f"tb esgf-fix-tool classify {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json --show 30"
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    info, s = steps(log)
    assert s[3]["state"] == "failed" and s[4]["state"] == "failed" and info["current"] == 4
    assert s[4]["detail"].startswith("fix iteration 1: the plan is empty — nothing the tool can fix")
    assert info["command"] == look and "apply-job" not in info["command"] and not info["alternative"]
    assert info["go_on"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/repack-job.sh"   # still the operator's call
    # the dry run done anyway (an older apply-job.sh): still nothing to do for real
    fixlog = tmp_path / "fixlog.dry-run.jsonl"
    fixlog.write_text("")
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(fixlog)], run_id="d1")
    info, s = steps(log)
    assert s[4]["state"] == "failed" and info["command"] == look
    # applied for real anyway: no QA iteration 2, it would find the same
    run_line(log, "2026-11-04", ["esgf-fix-tool", "apply", plan, "--only-under", WORK,
                                 "--fixlog", str(tmp_path / "fixlog.jsonl")], run_id="a1")
    info, s = steps(log)
    assert s[4]["state"] == "failed" and "nothing was fixed" in s[4]["detail"] and info["command"] == look
    assert "QA iteration 2" not in s[3]["detail"]


def test_a_plan_with_files_still_goes_to_the_dry_run(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    Path(plan).write_text(json.dumps({"files": {"/f0.nc": []}}))   # a plan with something: the dry run first
    info, s = steps(log)
    assert s[4]["state"] == "next" and info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def test_the_list_of_simulations_is_one_line_each_without_commands(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    copied(log)                                                     # SIM01: deduplicate to do
    milestone_line(log, "SIM02", "copied", "2026-11-01", work="/data/work/SIM02")
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", "/data/work/SIM02", "--only-under", "/data/work/SIM02"])
    run_line(log, "2026-11-02", ["esgqa", "-o", "/data/work/_runs/SIM02/qa_1", "/data/work/SIM02"])
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", "/data/work/_runs/SIM02/qa_1/r.json"], exit_code=20)
    milestone_line(log, "SIM03", "copied", "2026-11-01", work="/data/work/SIM03")
    unfinished_run(log, ["esgqa", "-o", "/data/work/_runs/SIM03/qa_1", "/data/work/SIM03"], "q3", heartbeat_age=10)
    lines = runner.invoke(etb.app, ["todo", "--log", str(log)]).output.splitlines()
    assert len(lines) == 4 and lines[-1] == "  details, commands and warnings: etb todo <SIMU>"
    sim01, sim02, sim03 = lines[:3]
    assert sim01.startswith("SIM01") and "TO DO" in sim01 and "step 2 deduplicate" in sim01
    # SIM02: QA blocked (exit 20), the known fixes go on meanwhile
    assert sim02.startswith("SIM02") and "TO DO" in sim02 and "step 4 fix" in sim02
    assert sim03.startswith("SIM03") and "RUNNING" in sim03 and "IN PROGRESS" not in sim03
    assert not any(token in "\n".join(lines[:3]) for token in (" tb ", "tb0 ", "ccc_msub", "SHARDS=", "-> "))


def test_files_laid_out_flat_in_work_are_said(tmp_path):
    """scen7-vl: 1527 files directly in WORK/CMIP7/ instead of WORK/CMIP7/<realm>/."""
    log, work = tmp_path / "runs.jsonl", tmp_path / "work" / "SIM05"
    (work / "CMIP7" / "ATM").mkdir(parents=True)
    (work / "CMIP7" / "ATM" / "ta_x.nc").write_text("")
    milestone_line(log, "SIM05", "copied", "2026-11-01", work=str(work))
    assert todo_json(log, "SIM05")["warnings"] == []                       # the source's layout: nothing to say
    for name in ("tas_x.nc", "tos_x.nc"):
        (work / "CMIP7" / name).write_text("")
    (warning,) = todo_json(log, "SIM05")["warnings"]
    assert warning.startswith(f"2 files directly in {work}/CMIP7/, not in a realm folder")
    assert "[1 warning]" in runner.invoke(etb.app, ["todo", "--log", str(log)]).output

def test_todo_shows_a_blocking_decision_and_a_move_without_link(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    _, s = steps(log)
    assert s[3]["state"] == "failed" and "new_rule" in s[3]["detail"]
    milestone_line(log, "SIM01", "fixed", "2026-11-05")
    run_line(log, "2026-11-06", ["esgdrs", "make", "upgrade", "-p", "cmip7", WORK])
    _, s = steps(log)
    assert s[3]["state"] == "skipped" and "milestone fixed recorded" in s[3]["detail"]   # the operator decided
    assert s[6]["state"] == "failed" and "WITHOUT --link" in s[6]["detail"]


def test_todo_ignores_other_simulations(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", "/data/work/SIM011", "--only-under", "/data/work"])
    assert steps(log)[1][2]["state"] == "next"   # SIM011 is not SIM01


def unfinished_run(log, argv, run_id, *, heartbeat_age=None, **extra):
    with log.open("a") as out:
        out.write(json.dumps({"run_id": run_id, "time": "2026-11-03T09:00:00+00:00", "event": "start",
                              "argv": argv, **extra}) + "\n")
    if heartbeat_age is not None:
        beat = etb._alive_dir(log) / run_id
        beat.parent.mkdir(exist_ok=True)
        beat.touch()
        os.utime(beat, (time.time() - heartbeat_age,) * 2)


@pytest.mark.parametrize("age,state", [(30, "running"), (3600, "dead"), (None, "dead")])
def test_todo_tells_running_from_dead_by_the_heartbeat(tmp_path, age, state):
    log = tmp_path / "runs.jsonl"
    copied(log)
    unfinished_run(log, ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK], "abc", heartbeat_age=age)
    info, s = steps(log)
    assert s[3]["state"] == state and info["current"] == 3
    strip = runner.invoke(etb.app, ["todo", "--log", str(log)]).output.split()[1]
    assert strip == "✓·" + etb.SYMBOL[state] + "········"   # running or dead comes first; step 2 not run yet


def test_todo_shows_a_copy_in_progress(tmp_path):
    log = tmp_path / "runs.jsonl"
    unfinished_run(log, ["etb", "copy", "/data/src/SIM05", "/data/work/SIM05"], "cp1", heartbeat_age=10,
                   simu="SIM05")
    info, s = steps(log, "SIM05")
    assert s[1]["state"] == "running" and "etb copy running since 2026-11-03 09:00" in info["next"]


def test_published_waits_then_reopen_starts_again_from_qa(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setattr(etb, "_today", lambda: etb.date(2026, 11, 20))
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"])
    for milestone, day in (("fixed", "2026-11-04"), ("linked", "2026-11-05"), ("published", "2026-11-06")):
        milestone_line(log, "SIM01", milestone, day)
    info, s = steps(log)
    assert info["category"] == "later" and s[11]["state"] == "waiting" and s[10]["state"] == "done"
    assert s[9]["state"] == "skipped"  # the pre-test is not in the log: the milestone vouches for it
    result = runner.invoke(etb.app, ["reopen", "SIM01", "--log", str(log), "--note", "v2: comment"])
    assert result.exit_code == 0 and "reopened" in result.output
    info, s = steps(log)
    assert info["category"] == "current" and info["current"] == 3 and info["reopened"]
    assert [s[i]["state"] for i in range(1, 12)] == ["done", "done", "next"] + ["todo"] * 8
    assert runner.invoke(etb.app, ["reopen", "SIM09", "--log", str(log)]).exit_code == 2


def test_todo_detail_lists_every_step(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    out = runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output.splitlines()
    assert out[0].startswith("SIM01") and "last milestone copied 2026-11-01" in out[0]
    assert out[1].split()[:3] == ["✓", "1", "copy"] and "copied, 3 files" in out[1]
    assert out[2].split()[:3] == ["▶", "2", "deduplicate"]
    assert out[9].split()[:4] == ["·", "9", "pre-test", "publication"]
    assert set(out[12]) == {"-"}  # the report above, what to do below
    assert out[13] == "  -> step 2 deduplicate: dry run first"
    assert out[14] == (f"     tb esgf-fix-tool deduplicate {WORK} --only-under {WORK} --dry-run "
                       f"--fixlog {RUN_DIR}/deduplicate.preview.jsonl")


def test_copy_and_run_are_recorded_with_a_heartbeat_removed_at_the_end(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    runner.invoke(etb.app, ["copy", str(src), str(work), "--log", str(log)])
    run(log, "true")
    out = runner.invoke(etb.app, ["log", "--log", str(log), "--json"]).output.splitlines()
    runs = [json.loads(line) for line in out]
    assert [r["argv"][:2] for r in runs] == [["etb", "copy"], ["true"]] and {r["status"] for r in runs} == {"ok"}
    assert runs[0]["simu"] == "SIM01"
    assert etb._alive_dir(log).is_dir() and not list(etb._alive_dir(log).iterdir())


# --- etb abandon / etb restart ---

def layout(tmp_path):
    """SRC, WORK and RUN of SIM01 on disk, copied on 2026-11-01, with a QA iteration and logs in RUN."""
    src, work, run_dir = tmp_path / "src" / "SIM01", tmp_path / "work" / "SIM01", tmp_path / "work" / "_runs" / "SIM01"
    for d in (src, work, run_dir / "qa_1"):
        d.mkdir(parents=True)
    for f in (src / "a.nc", work / "a.nc", run_dir / "qa_1" / "qa_result_x.json", run_dir / "fixplan_1.json",
              run_dir / "fixlog.jsonl", run_dir / "deduplicate.jsonl"):
        f.write_text("x")
    log = tmp_path / "work" / "etb-runs.jsonl"
    milestone_line(log, "SIM01", "copied", "2026-11-01", src=str(src), work=str(work), files=1)
    return log, src, work, run_dir


def cli(log, *args):
    return runner.invoke(etb.app, [*args, "--log", str(log)])



DRS_NAME = "ta_tpt-al-hxy-u_6hr_glb_g111_IPSL-CM6-ESMCO2_scen7-h_r1i1p1f1_202201010600-202701010000.nc"


def drs_simulation(tmp_path):
    """SIM01 through the DRS (a hard link per WORK file), the final QA and the mapfiles, before any restart."""
    log, _src, work, run_dir = layout(tmp_path)
    atm = work / "CMIP7" / "ATM"
    atm.mkdir(parents=True)
    (atm / DRS_NAME).write_text("data")
    root = tmp_path / "drs"
    sim = root / "MIP-DRS7/CMIP7/ScenarioMIP/IPSL/IPSL-CM6-ESMCO2/scen7-h/r1i1p1f1"
    files = sim / "glb/6hr/ta/tpt-al-hxy-u/g111/files/d20261130"
    files.mkdir(parents=True)
    os.link(atm / DRS_NAME, files / DRS_NAME)
    w = str(work)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", w, "--only-under", w])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{run_dir}/qa_1", w])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{run_dir}/qa_1/r.json"])     # clean
    milestone_line(log, "SIM01", "fixed", "2026-11-04")
    run_line(log, "2026-11-05", ["esgdrs", "make", "upgrade", "-p", "cmip7", "--root", str(root), "--version",
                                 "20261130", "--link", w])
    milestone_line(log, "SIM01", "linked", "2026-11-05")
    (run_dir / "qa_final").mkdir()
    (run_dir / "qa_final" / "qa_result_f_abc.json").write_text("{}")
    run_line(log, "2026-11-06", ["esgqa", "-b", "/files/", "-o", f"{run_dir}/qa_final", str(sim)])
    (work / "Mapfiles").mkdir()
    (work / "Mapfiles" / "x.map").write_text("")
    run_line(log, "2026-11-07", ["esgmapfile", "make", "-p", "cmip7", "--directory", str(sim), "--outdir",
                                 f"{w}/Mapfiles"])
    return log, work, run_dir, root, sim, files


def test_restart_from_the_repack_gives_the_undo_commands_first(tmp_path):
    """scen7-h: in the DRS without a real repack; the QA loop stays done, the DRS and what came after goes."""
    log, work, run_dir, _root, sim, _files = drs_simulation(tmp_path)
    assert cli(log, "restart", "SIM01", "--from", "5", "--note", "not repacked").exit_code == 0
    info, s = steps(log)
    assert s[3]["state"] == "done" and s[5]["state"] == "next" and s[6]["state"] == "todo"
    assert info["current"] == 5 and len(info["undo"]) == 3
    drs, qa, maps = info["undo"]
    assert drs.startswith(f'test -z "$(find {sim} -type f -links 1 | head -1)" && rm -rf {sim}')
    assert f"mv {run_dir}/qa_final {run_dir}/qa_final.before-" in qa and f"mv {work}/Mapfiles" in maps
    detail = cli(log, "todo", "SIM01").output
    assert "first undo what the later steps left (restarted from step 5" in detail and "then:" in detail
    assert "UNDO" in cli(log, "todo").output
    for command in info["undo"]:                                   # they work as given
        subprocess.run(command.split("   #")[0], shell=True, check=True)
    assert not sim.exists() and (work / "CMIP7" / "ATM" / DRS_NAME).read_text() == "data"
    assert not (run_dir / "qa_final").exists() and not (work / "Mapfiles").exists()
    assert todo_json(log, "SIM01")["undo"] == []                    # nothing left to undo


def test_the_drs_undo_refuses_a_file_that_lost_its_work_link_and_ends_once_redone(tmp_path):
    log, work, _run_dir, root, sim, files = drs_simulation(tmp_path)
    (files / "only_in_the_drs.nc").write_text("data")               # e.g. repacked in WORK after the DRS
    cli(log, "restart", "SIM01", "--from", "6")
    info, s = steps(log)
    assert s[5]["state"] == "done" and info["current"] == 6
    drs = info["undo"][0]
    assert subprocess.run(drs.split("   #")[0], shell=True).returncode != 0 and sim.exists()
    run_line(log, "2099-01-01", ["esgdrs", "make", "upgrade", "-p", "cmip7", "--root", str(root), "--version",
                                 "20990101", "--link", str(work)])  # the DRS done again
    assert not any("rm -rf" in command for command in todo_json(log, "SIM01")["undo"])


def test_restart_refusals(tmp_path):
    log, *_ = drs_simulation(tmp_path)
    assert cli(log, "restart", "SIM01", "--from", "4").exit_code == 2
    assert cli(log, "restart", "SIM01", "--from", "5", "--delete").exit_code == 2
    milestone_line(log, "SIM01", "published", "2026-11-08")
    result = cli(log, "restart", "SIM01", "--from", "5")
    assert result.exit_code == 2 and "unpublish it on ESGF first" in result.output

def test_abandon_hides_the_simulation_and_keeps_its_files_without_delete(tmp_path):
    log, _src, work, _run_dir = layout(tmp_path)
    result = cli(log, "abandon", "SIM01", "--note", "wrong simulation")
    assert result.exit_code == 0 and "its files are still there" in result.output and work.exists()
    assert "SIM01" not in cli(log, "todo").output and "1 done or abandoned" in cli(log, "todo").output
    info = todo_json(log, "SIM01")
    assert info["category"] == "abandoned" and info["next"].endswith("wrong simulation")
    assert "ABANDONED" in cli(log, "todo", "SIM01").output and "SIM01" in cli(log, "todo", "--all").output


def test_abandon_delete_removes_work_and_run_never_src(tmp_path):
    log, src, work, run_dir = layout(tmp_path)
    result = cli(log, "abandon", "SIM01", "--delete")
    assert result.exit_code == 0, result.output
    assert not work.exists() and not run_dir.exists() and (src / "a.nc").exists()
    assert milestones(log)[-1]["removed"] == [str(work), str(run_dir)]


def test_abandon_delete_is_refused_once_linked_or_outside_the_simulation(tmp_path):
    log, src, work, _run_dir = layout(tmp_path)
    milestone_line(log, "SIM01", "linked", "2026-11-05")
    assert cli(log, "abandon", "SIM01", "--delete").exit_code == 2 and work.exists()
    assert milestones(log)[-1]["milestone"] == "linked"   # nothing recorded
    other = tmp_path / "x"
    milestone_line(other, "SIM02", "copied", "2026-11-01", src=str(src), work=str(tmp_path / "work" / "OTHER"))
    result = cli(other, "abandon", "SIM02", "--delete")
    assert result.exit_code == 2 and "its name is not SIM02" in result.output


def test_restart_from_the_copy_removes_work_and_run_and_starts_again(tmp_path):
    log, src, work, run_dir = layout(tmp_path)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", str(work), "--only-under", str(work)])
    result = cli(log, "restart", "SIM01", "--from", "1", "--delete", "--note", "bad copy")
    assert result.exit_code == 0 and f"next: etb copy {src} {work}" in result.output
    assert not work.exists() and not run_dir.exists() and src.exists()
    info, s = steps(log)
    assert [s[i]["state"] for i in (1, 2)] == ["next", "todo"] and info["reset"].startswith("restarted from step 1")
    milestone_line(log, "SIM01", "copied", "2999-01-01", src=str(src), work=str(work), files=1)   # after the restart, recorded now
    assert steps(log)[1][1]["state"] == "done"


def test_restart_from_qa_keeps_work_and_the_deduplication(tmp_path):
    log, _src, work, run_dir = layout(tmp_path)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", str(work), "--only-under", str(work)])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{run_dir}/qa_1", str(work)])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{run_dir}/qa_1/r.json"], exit_code=10)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "apply", "p.json", "--only-under", str(work)])
    result = cli(log, "restart", "SIM01", "--from", "3", "--delete")
    assert result.exit_code == 0 and "fixes already applied to WORK are kept" in result.output
    assert work.exists() and (run_dir / "deduplicate.jsonl").exists()
    assert not any((run_dir / n).exists() for n in ("qa_1", "fixplan_1.json", "fixlog.jsonl"))
    _, s = steps(log)
    assert [s[i]["state"] for i in (1, 2, 3, 4)] == ["done", "done", "next", "todo"]


def test_restart_is_refused_once_linked_and_brings_an_abandoned_simulation_back(tmp_path):
    log, _src, _work, _run_dir = layout(tmp_path)
    assert cli(log, "restart", "SIM01", "--from", "2").exit_code == 2
    cli(log, "abandon", "SIM01")
    cli(log, "restart", "SIM01", "--from", "3")
    assert todo_json(log, "SIM01")["category"] == "current"
    milestone_line(log, "SIM01", "linked", "2099-01-01")   # after the restart
    result = cli(log, "restart", "SIM01", "--from", "3")
    assert result.exit_code == 2 and "--from 5 or 6" in result.output and "etb reopen SIM01" in result.output
    assert cli(log, "abandon", "SIM09").exit_code == 2


def test_copy_only_copies_the_named_sub_folders(tmp_path, manifest):
    src, work, log = simulation(tmp_path / "src"), tmp_path / "work" / "SIM01", tmp_path / "runs.jsonl"
    (src / "MONITORING").mkdir()
    (src / "MONITORING" / "m.nc").write_bytes(b"m" * 5)
    result = runner.invoke(etb.app, ["copy", str(src), str(work), "--only", "ATM", "--log", str(log)])
    assert result.exit_code == 0, result.output
    assert (work / "ATM/Output/ta.nc").exists() and not (work / "SRF").exists() and not (work / "MONITORING").exists()
    assert "copied 1 file(s)" in result.output and "in SRC/ATM" in result.output
    (m,) = milestones(log)
    assert m["only"] == ["ATM"] and m["files"] == 1 and m["work"] == str(work.resolve())
    again = runner.invoke(etb.app, ["copy", str(src), str(work), "--only", "ATM", "--log", str(log)])
    assert "copied 0 file(s), 1 already there" in again.output   # MONITORING is not missing: not asked for
    runs = [json.loads(line) for line in runner.invoke(etb.app, ["log", "--log", str(log), "--json"]).output.splitlines()]
    assert runs[0]["argv"][-2:] == ["--only", "ATM"]


@pytest.mark.parametrize("part", ["NOPE", "..", "ATM/Output"])
def test_copy_only_refuses_anything_but_a_sub_folder(tmp_path, part):
    src = simulation(tmp_path / "src")
    result = runner.invoke(etb.app, ["copy", str(src), str(tmp_path / "w" / "SIM01"), "--only", part,
                                     "--log", str(tmp_path / "l.jsonl")])
    assert result.exit_code == 2 and "not a sub-folder" in result.output


def test_todo_gives_the_command_of_every_later_step(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setattr(etb, "_today", lambda: etb.date(2027, 3, 1))
    copied(log)
    milestone_line(log, "SIM01", "fixed", "2026-11-05")

    def command():
        return todo_json(log, "SIM01")["command"]
    assert command() == f"tb esgdrs make tree -p $PROJECT --root $DRS_ROOT {WORK}"
    run_line(log, "2026-11-06", ["esgdrs", "make", "tree", "-p", "cmip7", "--root", "/drs", WORK])
    assert command() == f"tb esgdrs make upgrade -p $PROJECT --root $DRS_ROOT --version $VERSION --link {WORK}"
    run_line(log, "2026-11-06", ["esgdrs", "make", "upgrade", "-p", "cmip7", "--link", WORK])
    assert command() == "tb etb done SIM01 linked --note v$VERSION"
    milestone_line(log, "SIM01", "linked", "2026-11-07")
    assert command() == f"tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -b /files/ -o {RUN_DIR}/qa_final $DRS_SIMU"
    run_line(log, "2026-11-08", ["esgqa", "-o", f"{RUN_DIR}/qa_final", "/drs/MIP-DRS7/x"])
    assert command() == f"tb esgf-fix-tool classify {RUN_DIR}/qa_final/qa_result_*[0-9a-f].json --final"
    run_line(log, "2026-11-08", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_final/r.json", "--final"], exit_code=20)
    assert command().startswith("tb esgf-fix-tool classify") and command().endswith("--final --show 30")
    run_line(log, "2026-11-09", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_final/r.json", "--final"])
    assert command() == etb.mapfile_loop_command("$PROJECT", RUN_DIR, "8", "$DRS_SIMU")
    assert command().startswith("tb sh -c 'p=$1; log=$2; n=$3; shift 3;") and "--outdir \"$d/.mapfiles\"" in command()
    assert todo_json(log, "SIM01")["current"] == 8
    run_line(log, "2026-11-09", mapfile_loop(VARIANT))
    info = todo_json(log, "SIM01")
    assert info["current"] == 9 and info["command"] == (
        f"tb map2stac {VARIANT}/.mapfiles --data-node $ESGF_DATA_NODE --data-root $DRS_ROOT=$ESGF_DATA_ROOT "
        f"--esgvoc-schema -o {RUN_DIR}/stac")
    assert "validate them against the esgvoc schema" in info["next"]
    run_line(log, "2026-11-09", ["map2stac", f"{VARIANT}/.mapfiles", "--esgvoc-schema", "-o", f"{RUN_DIR}/stac"])
    info = todo_json(log, "SIM01")
    assert info["current"] == 10 and info["command"] == "tb etb done SIM01 published"
    assert f"publish from the ESGF VM with the mapfiles in {VARIANT}/.mapfiles" in info["next"]
    milestone_line(log, "SIM01", "published", "2026-11-10")
    assert command() == "rm -r /data/src/SIM01 && tb etb done SIM01 src-removed"


def test_todo_replays_a_dead_or_failed_command_and_points_to_the_failures(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    argv = ["/app/.venv/bin/esgqa", "-t", "cf:1.11", "-o", f"{RUN_DIR}/qa_1", WORK]
    unfinished_run(log, argv, "dead1", heartbeat_age=3600)
    assert todo_json(log, "SIM01")["command"] == f"tb esgqa -t cf:1.11 -o {RUN_DIR}/qa_1 {WORK}"
    run_line(log, "2026-11-04", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK], exit_code=1)
    _, s = steps(log)
    assert s[2]["state"] == "failed" and s[2]["command"].startswith("grep") and "deduplicate.jsonl" in s[2]["command"]


def test_todo_suggests_the_site_jobs_for_heavy_steps_when_configured(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_COPY", "SIMU={simu} ccc_msub -r dsync-{simu} /s/copy-dsync.sh")
    monkeypatch.setenv("ETB_JOB_QA", "SIMU={simu} ccc_msub -r qa-{simu} /s/qa-job.sh")
    unfinished_run(log, ["etb", "copy", "/data/src/SIM05", "/data/work/SIM05"], "cp1", simu="SIM05")  # dead
    milestone_line(log, "SIM06", "fixed", "2026-11-01")   # a known simulation with no copy recorded
    copied(log)
    assert todo_json(log, "SIM01")["command"].startswith(f"tb esgf-fix-tool deduplicate {WORK}")  # not heavy
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    assert todo_json(log, "SIM01")["command"] == "SIMU=SIM01 ccc_msub -r qa-SIM01 /s/qa-job.sh"
    unfinished_run(log, ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK], "qa1", heartbeat_age=3600)   # dead: the job resumes
    info = todo_json(log, "SIM01")
    assert info["current"] == 3 and info["command"] == "SIMU=SIM01 ccc_msub -r qa-SIM01 /s/qa-job.sh"
    run_line(log, "2026-11-05", ["esgf-fix-tool", "apply", "p.json", "--only-under", WORK])
    assert todo_json(log, "SIM01")["command"] == "SIMU=SIM01 ccc_msub -r qa-SIM01 /s/qa-job.sh"   # QA N+1


def test_todo_suggests_the_copy_job_alone(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    milestone_line(log, "SIM07", "abandoned", "2026-11-01")
    milestone_line(log, "SIM07", "restarted", "2026-11-02", from_step=1)
    assert todo_json(log, "SIM07")["command"] == "tb etb copy $SRC $WORK --only $COPY_ONLY"
    monkeypatch.setenv("ETB_JOB_COPY", "SIMU={simu} ccc_msub copy-dsync.sh")
    assert todo_json(log, "SIM07")["command"] == "SIMU=SIM07 ccc_msub copy-dsync.sh"  # it runs the check itself


def plan_and_fixlog(tmp_path, run_id, done=2, other=1, total=3):
    plan, fixlog = tmp_path / "fixplan_1.json", tmp_path / "fixlog.jsonl"
    plan.write_text(json.dumps({"files": {f"/f{i}.nc": [] for i in range(total)}}))
    lines = [{"etb_run_id": run_id, "file": f"/f{i}.nc", "status": "failed" if i == 0 else "done"} for i in range(done)]
    lines += [{"etb_run_id": "older", "file": "/f2.nc", "status": "done"} for _ in range(other)]   # not this run
    fixlog.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return str(plan), str(fixlog)


@pytest.mark.parametrize("age,state", [(30, "running"), (3600, "dead")])
def test_todo_shows_how_far_a_running_or_dead_apply_got(tmp_path, age, state):
    log = tmp_path / "runs.jsonl"
    copied(log)
    plan, fixlog = plan_and_fixlog(tmp_path, "ap1")
    unfinished_run(log, ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--fixlog", fixlog], "ap1",
                   heartbeat_age=age)
    info, s = steps(log)
    assert s[4]["state"] == state and info["current"] == 4
    assert "2/3 files (67%), 1 failed" in s[4]["detail"]
    assert ("left" in s[4]["detail"]) == (state == "running")


def test_todo_shows_a_running_dry_run_with_its_progress(tmp_path):
    log = tmp_path / "runs.jsonl"
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-02", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    plan, fixlog = plan_and_fixlog(tmp_path, "dry1", done=1, other=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])   # before the dry run
    unfinished_run(log, ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run", "--fixlog", fixlog],
                   "dry1", heartbeat_age=10)
    _, s = steps(log)
    assert s[4]["state"] == "running" and "dry run running" in s[4]["detail"] and "1/3 files" in s[4]["detail"]


def test_todo_suggests_the_apply_job_dry_run_then_for_real(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    job = "SIMU={simu} ccc_msub -r apply-{simu} /s/apply-job.sh"
    monkeypatch.setenv("ETB_JOB_APPLY", job)
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    real = job.replace("{simu}", "SIM01")
    assert todo_json(log, "SIM01")["command"] == "DRYRUN=1 " + real   # the job writes the plan itself
    run_line(log, "2026-11-04", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", f"{RUN_DIR}/fixplan_1.json"])
    assert todo_json(log, "SIM01")["command"] == "DRYRUN=1 " + real
    run_line(log, "2026-11-04", ["esgf-fix-tool", "apply", f"{RUN_DIR}/fixplan_1.json", "--only-under", WORK,
                                 "--dry-run"])
    assert todo_json(log, "SIM01")["command"] == real
    unfinished_run(log, ["esgf-fix-tool", "apply", f"{RUN_DIR}/fixplan_1.json", "--only-under", WORK], "ap2",
                   heartbeat_age=3600)
    info = todo_json(log, "SIM01")
    assert info["current"] == 4 and info["command"] == "RESUME=1 " + real   # dead: resume with the job


def sharded_iteration(tmp_path, log, total=4):
    """SIM01 at fix iteration 1 (classify exit 10), with a plan of `total` files."""
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    run_line(log, "2026-11-02", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    plan = tmp_path / "fixplan_1.json"
    plan.write_text(json.dumps({"files": {f"/f{i}.nc": [] for i in range(total)}}))
    return str(plan)


def shard_run(log, tmp_path, plan, k, total, files, *, run_id, exit_code=0, ended=True, heartbeat_age=None, failed=()):
    fixlog = tmp_path / f"fixlog.shard-{k}.jsonl"
    with fixlog.open("a") as out:
        for f in files:
            out.write(json.dumps({"etb_run_id": run_id, "file": f, **(
                {"status": "failed", "error": {"message": "Unreviewed cell_methods for temperature ta: 'x'"}}
                if f in failed else {"status": "done", "steps": [{"changed": True}]})}) + "\n")
    argv = ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--shard", f"{k}/{total}", "--fixlog", str(fixlog)]
    if ended:
        run_line(log, "2026-11-03", argv, exit_code=exit_code, run_id=run_id)
    else:
        unfinished_run(log, argv, run_id, heartbeat_age=heartbeat_age)


def test_todo_waits_for_every_shard_then_suggests_the_next_qa(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_APPLY", "SIMU={simu} ccc_msub /s/apply-job.sh")
    plan = sharded_iteration(tmp_path, log)
    shard_run(log, tmp_path, plan, 1, 2, ["/f0.nc", "/f2.nc"], run_id="s1")
    info, s = steps(log)
    assert s[4]["state"] == "next" and "shard 2 of 2 still to run: 2/4 files (50%)" in s[4]["detail"]
    assert info["command"] == "SHARD=2/2 RESUME=1 SIMU=SIM01 ccc_msub /s/apply-job.sh"
    shard_run(log, tmp_path, plan, 2, 2, ["/f1.nc"], run_id="s2", ended=False, heartbeat_age=10)
    info, s = steps(log)
    assert s[4]["state"] == "running" and "shard 2/2 running" in s[4]["detail"] and "3/4 files (75%)" in s[4]["detail"]
    shard_run(log, tmp_path, plan, 2, 2, ["/f3.nc"], run_id="s2b")
    info, s = steps(log)
    assert s[4]["state"] == "done" and s[3]["state"] == "next"
    assert s[4]["detail"] == "apply, fix iteration 1 — 4 files: changed 4 · nothing to change 0 · failed 0"
    assert info["command"].startswith("tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -o " + f"{RUN_DIR}/qa_2")



def dry_shard(log, tmp_path, plan, k, total, files, *, run_id, exit_code=0, ended=True, heartbeat_age=None, failed=()):
    fixlog = tmp_path / f"fixlog.dry-run.shard-{k}.jsonl"
    with fixlog.open("a") as out:
        for f in files:
            out.write(json.dumps({"etb_run_id": run_id, "file": f, "dry_run": True,
                                  **({"status": "failed", "error": {"message": "Unreviewed time semantics"}}
                                     if f in failed else {"status": "done", "steps": [{"changed": True}]})}) + "\n")
    argv = ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--workers", "16", "--shard", f"{k}/{total}",
            "--dry-run", "--fixlog", str(fixlog)]
    if ended:
        run_line(log, "2026-11-03", argv, exit_code=exit_code, run_id=run_id)
    else:
        unfinished_run(log, argv, run_id, heartbeat_age=heartbeat_age)


SHARDS_JOB = "SIMU={simu} SHARDS=auto bash /s/apply-job.sh"


def test_todo_suggests_the_shard_launcher_for_the_dry_run_and_the_real_apply(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_APPLY", "SIMU={simu} ccc_msub /s/apply-job.sh")
    monkeypatch.setenv("ETB_JOB_APPLY_SHARDS", SHARDS_JOB)
    plan = sharded_iteration(tmp_path, log)
    info, s = steps(log)
    assert "plan + dry run, as jobs" in s[4]["detail"]
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    dry_shard(log, tmp_path, plan, 1, 2, ["/f0.nc", "/f2.nc"], run_id="d1")
    dry_shard(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="d2")
    info, s = steps(log)
    assert s[4]["state"] == "next" and "dry run done — 4 files: would change 4 · nothing to change 0 · refused 0, now for real" in s[4]["detail"]
    assert info["command"] == "SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def test_todo_waits_for_every_dry_run_shard(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_APPLY", "SIMU={simu} ccc_msub /s/apply-job.sh")
    monkeypatch.setenv("ETB_JOB_APPLY_SHARDS", SHARDS_JOB)
    plan = sharded_iteration(tmp_path, log)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    dry_shard(log, tmp_path, plan, 1, 2, ["/f0.nc", "/f2.nc"], run_id="d1")
    dry_shard(log, tmp_path, plan, 2, 2, ["/f1.nc"], run_id="d2", ended=False, heartbeat_age=10)
    info, s = steps(log)
    assert s[4]["state"] == "running" and "apply dry run (2/2 shards) running" in s[4]["detail"]
    assert "3/4 files (75%)" in s[4]["detail"]
    # the second shard killed: run that shard's dry run again
    dry_shard(log, tmp_path, plan, 2, 2, [], run_id="d2b", ended=False, heartbeat_age=3600)
    info, s = steps(log)
    assert s[4]["state"] == "dead" and "apply dry run, shard 2/2 stopped" in s[4]["detail"]
    assert info["command"] == "DRYRUN=1 SHARD=2/2 SIMU=SIM01 ccc_msub /s/apply-job.sh"
    # done, with files that would fail (exit 1): on to the real apply
    dry_shard(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="d2c", exit_code=1, failed={"/f3.nc"})
    info, s = steps(log)
    assert s[4]["state"] == "next" and ("4 files: would change 3 · nothing to change 0 · refused 1 (1 Unreviewed time "
                                        "semantics): the refused files stay for the next QA, now for real") in s[4]["detail"]
    assert info["command"] == "SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def test_a_missing_dry_run_shard_is_still_to_run(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setenv("ETB_JOB_APPLY", "SIMU={simu} ccc_msub /s/apply-job.sh")
    plan = sharded_iteration(tmp_path, log)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    dry_shard(log, tmp_path, plan, 1, 3, ["/f0.nc"], run_id="d1")
    info, s = steps(log)
    assert s[4]["state"] == "next" and "apply dry run, shard 2/3 still to run" in s[4]["detail"]
    assert info["command"] == "DRYRUN=1 SHARD=2/3 SIMU=SIM01 ccc_msub /s/apply-job.sh"

def test_todo_resumes_a_dead_shard_or_a_dead_whole_apply(tmp_path):
    log = tmp_path / "runs.jsonl"
    plan = sharded_iteration(tmp_path, log)
    shard_run(log, tmp_path, plan, 1, 2, ["/f0.nc"], run_id="s1", ended=False, heartbeat_age=3600)
    shard_run(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="s2")
    info, s = steps(log)
    assert s[4]["state"] == "dead" and "shard 1/2 stopped" in s[4]["detail"]
    assert info["command"] == (f"tb esgf-fix-tool apply {plan} --only-under {WORK} --workers 8 --shard 1/2 "
                               f"--resume '{RUN_DIR}/fixlog*.jsonl' --fixlog {RUN_DIR}/fixlog.shard-1.jsonl")
    other = tmp_path / "other"
    other.mkdir()
    log2 = other / "runs.jsonl"
    plan2 = sharded_iteration(other, log2)
    unfinished_run(log2, ["esgf-fix-tool", "apply", plan2, "--only-under", WORK], "w1", heartbeat_age=3600)
    info, s = steps(log2)
    assert s[4]["state"] == "dead" and "resume it" in s[4]["detail"]
    assert f"--resume '{RUN_DIR}/fixlog*.jsonl'" in info["command"]
    run_line(log2, "2026-11-04", ["esgf-fix-tool", "apply", plan2, "--only-under", WORK, "--resume", "x.jsonl"])
    assert steps(log2)[1][4]["state"] == "done"   # the resume finished the plan


def classified(tmp_path, log, code, summary=None):
    """SIM01 after QA 1 and a classify exit `code`, with its esgf-fix-tool summary next to the report."""
    copied(log)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "deduplicate", WORK, "--only-under", WORK])
    report = tmp_path / "_runs" / "SIM01" / "qa_1" / "qa_result_20261119-1203_abc.json"   # names SIM01, as $RUN does
    report.parent.mkdir(parents=True)
    report.write_text("{}")
    if summary is not None:
        report.with_name("qa_result_20261119-1203_abc.classify.json").write_text(json.dumps(summary))
    run_line(log, "2026-11-03", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "classify", str(report)], exit_code=code)


SUMMARY = {"blocking": {"findings": 8625, "files": 3013, "fix": 960, "unknown": 7619, "fix_missing": 30,
                        "upstream": 16}, "known_checker_errors": {"E001": 31}, "unknown_checker_errors": 0}


def test_the_qa_step_shows_the_classify_summary(tmp_path):
    log = tmp_path / "runs.jsonl"
    classified(tmp_path, log, 10, SUMMARY)
    _, s = steps(log)
    assert s[3]["detail"] == ("iteration 1: classify exit 10 (known) — 8625 blocking: rule + fix 960 · no rule 7619 · "
                              "rule, no fix 30 · upstream 16 · known checker errors 31")


@pytest.mark.parametrize("code", [20, 40])
def test_a_blocked_qa_moves_on_to_the_known_fixes(tmp_path, code):
    log = tmp_path / "runs.jsonl"
    classified(tmp_path, log, code, dict(SUMMARY, unknown_checker_errors=2) if code == 40 else SUMMARY)
    info, s = steps(log)
    assert s[3]["state"] == "failed" and s[4]["state"] == "next" and info["current"] == 4
    assert "meanwhile, the fixable findings" in s[4]["detail"]
    assert info["command"] == f"tb esgf-fix-tool plan {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json -o {RUN_DIR}/fixplan_1.json"
    if code == 40:
        assert "checker crashed on 2 files" in s[3]["detail"] and "run it again" not in s[3]["detail"]


def test_no_change_stays_on_the_qa_step(tmp_path):
    log = tmp_path / "runs.jsonl"
    classified(tmp_path, log, 30)          # the fixes don't work: no point running them again
    info, s = steps(log)
    assert info["current"] == 3 and s[4]["state"] == "todo" and info["command"].startswith("tb esgf-fix-tool classify")


def test_shards_that_ended_with_failed_files_finish_the_iteration(tmp_path):
    log = tmp_path / "runs.jsonl"
    plan = sharded_iteration(tmp_path, log)
    shard_run(log, tmp_path, plan, 1, 2, ["/f0.nc", "/f2.nc"], run_id="s1", exit_code=1, failed={"/f2.nc"})
    shard_run(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="s2")
    info, s = steps(log)
    assert s[4]["state"] == "done" and s[4]["detail"] == (
        "apply, fix iteration 1 — 4 files: changed 3 · nothing to change 0 · failed 1 (1 Unreviewed cell_methods for "
        "temperature ta): the failed files come back in the next QA")
    assert s[3]["state"] == "next" and info["command"].startswith(f"tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -o {RUN_DIR}/qa_2")


def test_a_shard_that_stopped_with_another_error_is_still_flagged(tmp_path):
    log = tmp_path / "runs.jsonl"
    plan = sharded_iteration(tmp_path, log)
    shard_run(log, tmp_path, plan, 1, 2, [], run_id="s1", exit_code=2)                     # e.g. a bad option
    shard_run(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="s2")
    _, s = steps(log)
    assert s[4]["state"] == "failed" and "shard 1/2 exit 2" in s[4]["detail"]


def test_a_dry_run_with_failing_files_moves_on_to_the_real_run(tmp_path):
    log = tmp_path / "runs.jsonl"
    plan = sharded_iteration(tmp_path, log)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    fixlog = tmp_path / "fixlog.dry-run.jsonl"
    fixlog.write_text("".join(json.dumps({"etb_run_id": "d1", "file": f"/f{i}.nc", "status": "failed" if i < 2
                                          else "done", "steps": [{"changed": True}], "dry_run": True}) + "\n" for i in range(4)))
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(fixlog)], exit_code=1, run_id="d1")
    info, s = steps(log)
    assert s[4]["state"] == "next" and "4 files: would change 2 · nothing to change 0 · refused 2 (2 unknown error)" in s[4]["detail"]
    assert "--dry-run" not in info["command"] and info["command"].startswith(f"tb esgf-fix-tool apply {plan}")


def test_the_final_qa_as_a_job_when_the_site_has_one(tmp_path, monkeypatch):
    log, work = tmp_path / "runs.jsonl", tmp_path / "work" / "SIM01"
    work.mkdir(parents=True)
    monkeypatch.setenv("ETB_JOB_FINAL_QA", "SIMU={simu} FINAL=1 ccc_msub /s/qa-job.sh")
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/data/src/SIM01", work=str(work), files=1)
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    info, s = steps(log)
    assert info["current"] == 7 and info["command"] == "SIMU=SIM01 FINAL=1 ccc_msub /s/qa-job.sh"
    final = ["esgqa", "-o", f"{tmp_path}/work/_runs/SIM01/qa_final", "/drs/MIP-DRS7/x"]
    run_line(log, "2026-11-04", final, exit_code=1)  # cut or crashed: the job again
    info, s = steps(log)
    assert s[7]["state"] == "failed" and info["command"] == "SIMU=SIM01 FINAL=1 ccc_msub /s/qa-job.sh"
    run_line(log, "2026-11-05", final)
    assert todo_json(log, "SIM01")["command"].endswith("--final")


def test_mapfiles_after_the_final_gate_as_a_job_and_counted(tmp_path, monkeypatch):
    log, work = tmp_path / "runs.jsonl", tmp_path / "work" / "SIM01"
    (work / "Mapfiles").mkdir(parents=True)
    monkeypatch.setenv("ETB_JOB_MAPFILE", "SIMU={simu} ccc_msub /s/mapfile-job.sh")
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/data/src/SIM01", work=str(work), files=1)
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    run_line(log, "2026-11-04", ["esgqa", "-o", f"{tmp_path}/work/_runs/SIM01/qa_final", "/drs/MIP-DRS7/x"])
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", f"{tmp_path}/work/_runs/SIM01/qa_final/r.json",
                                 "--final"], exit_code=20)
    info, s = steps(log)
    assert s[7]["state"] == "failed" and info["current"] == 7 and info["command"].endswith("--final --show 30")
    run_line(log, "2026-11-05", ["esgf-fix-tool", "classify", f"{tmp_path}/work/_runs/SIM01/qa_final/r.json", "--final"])
    info, s = steps(log)
    assert s[7]["state"] == "done" and info["current"] == 8
    assert info["command"] == "SIMU=SIM01 ccc_msub /s/mapfile-job.sh"
    for name in ("a.v20261120.map", "b.v20261120.map"):
        (work / "Mapfiles" / name).write_text("x")
    run_line(log, "2026-11-06", ["esgmapfile", "make", "-p", "cmip7", "--outdir", str(work / "Mapfiles")])
    info, s = steps(log)
    assert s[8]["state"] == "done" and s[8]["detail"] == f"2 mapfiles in {work}/Mapfiles" and info["current"] == 9


# --- step 9: pre-test publication (map2stac) ---

STAC_JOB = "SIMU={simu} ccc_msub -r stac-{simu} /s/stac-job.sh"


def mapped(tmp_path, log, monkeypatch, job=True):
    """A simulation with its mapfiles made (step 8 done), its WORK and RUN under tmp_path; (work, stac dir)."""
    work = tmp_path / "work" / "SIM01"
    (work / "Mapfiles").mkdir(parents=True)
    if job:
        monkeypatch.setenv("ETB_JOB_STAC", STAC_JOB)
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/data/src/SIM01", work=str(work), files=1)
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", f"{tmp_path}/work/_runs/SIM01/qa_final/r.json", "--final"])
    run_line(log, "2026-11-05", ["esgmapfile", "make", "-p", "cmip7", "--outdir", str(work / "Mapfiles")])
    return work, tmp_path / "work" / "_runs" / "SIM01" / "stac"


def map2stac_run(log, work, stac, day, exit_code=0, summary=None, validate=True, run_id=None):
    """A recorded map2stac run, and the summary it leaves next to the items (its time: the end of the run)."""
    run_line(log, day, ["map2stac", f"{work}/Mapfiles", *(["--esgvoc-schema"] if validate else []), "-o", str(stac)],
             exit_code=exit_code, run_id=run_id)
    if summary is not None:
        stac.mkdir(parents=True, exist_ok=True)
        (stac / etb.STAC_SUMMARY).write_text(json.dumps({"time": f"{day}T09:29:00+00:00", "exit_code": exit_code,
                                                         "validated": validate, **summary}))


def test_after_the_mapfiles_the_pre_test_as_a_job_or_without(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    info, s = steps(log)
    assert s[8]["state"] == "done" and info["current"] == 9 and s[9]["name"] == "pre-test publication"
    assert info["command"] == "SIMU=SIM01 ccc_msub -r stac-SIM01 /s/stac-job.sh"
    assert info["alternative"] == (f"tb map2stac {work}/Mapfiles --data-node $ESGF_DATA_NODE --data-root "
                                   f"$DRS_ROOT=$ESGF_DATA_ROOT --esgvoc-schema -o {stac}")
    out = runner.invoke(etb.app, ["todo", "SIM01", "--log", str(log)]).output
    assert "without a job (a short step, on the login node):" in out and "next, if everything is normal:" in out


def test_the_pre_test_without_a_job_when_the_site_has_none(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.delenv("ETB_JOB_STAC", raising=False)
    work, stac = mapped(tmp_path, log, monkeypatch, job=False)
    info = todo_json(log, "SIM01")
    assert info["command"].startswith(f"tb map2stac {work}/Mapfiles ") and not info["alternative"]


def test_valid_items_then_publication(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    map2stac_run(log, work, stac, "2026-11-06", summary={"mapfiles": 3, "built": 3, "not_built": 0,
                                                         "valid": 3, "invalid": 0})
    info, s = steps(log)
    assert s[9]["state"] == "done" and s[9]["detail"] == f"STAC items: 3 valid, 0 invalid in {stac}"
    assert info["current"] == 10 and info["command"] == "tb etb done SIM01 published"


def test_invalid_items_block_and_show_what_is_wrong(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    map2stac_run(log, work, stac, "2026-11-06", exit_code=1,
                 summary={"mapfiles": 3, "built": 3, "not_built": 0, "valid": 2, "invalid": 1})
    info, s = steps(log)
    assert s[9]["state"] == "failed" and info["current"] == 9
    assert s[9]["detail"] == "map2stac exit 1: items not valid against the schema: 2 valid, 1 invalid"
    assert info["command"].startswith("grep ") and f"{stac}/map2stac.json" in info["command"]
    assert _status(info) == "BLOCKED"
    map2stac_run(log, work, stac, "2026-11-07", exit_code=3,
                 summary={"mapfiles": 3, "built": 2, "not_built": 1, "valid": 2, "invalid": 0})
    detail = steps(log)[1][9]["detail"]
    assert detail == "map2stac exit 3: mapfiles that could not be made into an item: 2 valid, 0 invalid, 1 not built"


def _status(info):
    return etb._status(info)


def test_an_earlier_summary_is_not_this_runs(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    map2stac_run(log, work, stac, "2026-11-06", summary={"built": 3, "valid": 3, "invalid": 0})
    map2stac_run(log, work, stac, "2026-11-07")  # this run left no summary (killed before the end?)
    assert steps(log)[1][9]["detail"] == f"STAC items built in {stac}"


def test_built_but_not_validated_asks_for_the_schema(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    map2stac_run(log, work, stac, "2026-11-06", validate=False, summary={"built": 3, "not_built": 0})
    info, s = steps(log)
    assert s[9]["state"] == "next" and "not validated" in s[9]["detail"] and info["current"] == 9
    assert info["command"] == "SIMU=SIM01 ccc_msub -r stac-SIM01 /s/stac-job.sh"


def test_new_mapfiles_are_tested_again(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    map2stac_run(log, work, stac, "2026-11-06", summary={"built": 3, "valid": 3, "invalid": 0})
    run_line(log, "2026-11-07", ["esgmapfile", "make", "-p", "cmip7", "--outdir", str(work / "Mapfiles")])
    info, s = steps(log)
    assert s[9]["state"] == "next" and "test them again" in s[9]["detail"] and info["current"] == 9


def test_a_dead_pre_test_job_is_submitted_again(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    unfinished_run(log, ["map2stac", f"{work}/Mapfiles", "--esgvoc-schema", "-o", str(stac)], "dead1",
                   time="2026-11-06T09:00:00+00:00")  # after the mapfiles: an older run would not count
    info, s = steps(log)
    assert s[9]["state"] == "dead" and info["command"] == "SIMU=SIM01 ccc_msub -r stac-SIM01 /s/stac-job.sh"


def test_a_queued_pre_test_job_is_in_progress(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    now = datetime.now(UTC).replace(microsecond=0)
    queued = log.parent / "_runs" / "SIM01"   # next to the shared log, where etb_msub writes
    queued.mkdir(parents=True)
    (queued / etb.SUBMITTED).write_text(json.dumps(
        {"time": now.isoformat(), "job_id": "42", "name": "stac-SIM01", "simu": "SIM01"}) + "\n")
    info, s = steps(log)
    assert s[9]["state"] == "running" and "waiting in the queue: 42" in s[9]["detail"] and info["command"] == ""


def test_a_published_simulation_cannot_restart_and_the_source_waits(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    monkeypatch.setattr(etb, "_today", lambda: etb.date(2026, 11, 20))
    work, stac = mapped(tmp_path, log, monkeypatch)
    milestone_line(log, "SIM01", "published", "2026-11-10")
    info, s = steps(log)
    assert s[9]["state"] == "skipped" and s[10]["state"] == "done" and s[11]["state"] == "waiting"
    result = runner.invoke(etb.app, ["restart", "SIM01", "--from", "8", "--log", str(log)])
    assert result.exit_code == 2 and "is published" in result.output


# --- step 8: the mapfiles in <variant>/.mapfiles of the DRS ---

def linked_and_gated(tmp_path, log, work=None):
    work = work or tmp_path / "work" / "SIM01"
    work.mkdir(parents=True, exist_ok=True)
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/data/src/SIM01", work=str(work), files=1)
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", f"{tmp_path}/work/_runs/SIM01/qa_final/r.json", "--final"])
    return work, tmp_path / "work" / "_runs" / "SIM01"


def test_mapfiles_go_to_each_variant_folder_and_are_counted(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    variants = [tmp_path / "drs" / a / "r1i1p1f1" for a in ("CMIP", "ScenarioMIP")]
    for i, v in enumerate(variants):
        (v / ".mapfiles").mkdir(parents=True)
        for k in range(i + 1):
            (v / ".mapfiles" / f"d{k}.v20261214.map").write_text("x")
    run_line(log, "2026-11-05", mapfile_loop(*map(str, variants), log_dir=str(run_dir)))
    info, s = steps(log)
    assert s[8]["state"] == "done" and info["current"] == 9
    assert s[8]["detail"] == f"3 mapfiles in {variants[0]}/.mapfiles, {variants[1]}/.mapfiles"
    assert info["command"].startswith(f"tb map2stac {variants[0]}/.mapfiles {variants[1]}/.mapfiles --data-node")


def test_a_failed_mapfile_loop_is_given_again(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    monkeypatch.setenv("ETB_JOB_MAPFILE", "SIMU={simu} ccc_msub /s/mapfile-job.sh")
    run_line(log, "2026-11-05", mapfile_loop(VARIANT, log_dir=str(run_dir)), exit_code=1)  # one variant failed
    info, s = steps(log)
    assert s[8]["state"] == "failed" and info["current"] == 8


def test_the_mapfile_loop_is_this_simulations_by_its_log_folder(tmp_path):
    """The DRS paths do not name the simulation: the RUN folder given as --log does (even with no copy milestone)."""
    log = tmp_path / "runs.jsonl"
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", "/w/_runs/SIM01/qa_final/r.json", "--final"])
    run_line(log, "2026-11-05", mapfile_loop(VARIANT, log_dir="/w/_runs/SIM01"))
    run_line(log, "2026-11-05", mapfile_loop(VARIANT, log_dir="/w/_runs/OTHER"), exit_code=1)  # another simulation's
    info, s = steps(log)
    assert s[8]["state"] == "done" and info["current"] == 9
    assert info["command"].startswith(f"tb map2stac {VARIANT}/.mapfiles ")


def test_without_a_copy_milestone_the_loop_still_names_the_run_folder(tmp_path):
    """CM7-FT-pi-s.01: no copy milestone, so RUN is unknown ($RUN): it is an argument, expanded by the shell before
    it is recorded, never inside the quoted script (where it would stay $RUN and name nothing)."""
    log = tmp_path / "runs.jsonl"
    for milestone, day in (("fixed", "2026-11-02"), ("linked", "2026-11-03")):
        milestone_line(log, "SIM01", milestone, day)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", "/w/_runs/SIM01/qa_final/r.json", "--final"])
    command = todo_json(log, "SIM01")["command"]
    script, after = command.split("' _ ")
    assert "$RUN" not in script and after == "$PROJECT $RUN 8 $DRS_SIMU"


def test_published_is_backed_by_the_mapfile_loop(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    run_line(log, "2026-11-05", mapfile_loop(VARIANT, log_dir=str(run_dir)))
    milestone_line(log, "SIM01", "published", "2026-11-06")
    assert not any(w.startswith("published") for w in todo_json(log, "SIM01")["warnings"])


def test_the_flat_mapfiles_of_before_are_still_understood(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    (work / "Mapfiles").mkdir()
    (work / "Mapfiles" / "a.v1.map").write_text("x")
    run_line(log, "2026-11-05", ["esgmapfile", "make", "-p", "cmip7", "--outdir", str(work / "Mapfiles")])
    info, s = steps(log)
    assert s[8]["detail"] == f"1 mapfiles in {work}/Mapfiles"
    assert info["command"].startswith(f"tb map2stac {work}/Mapfiles --data-node")


def test_restart_from_the_mapfiles_sets_the_variant_mapfiles_aside(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    variant = tmp_path / "drs" / "r1i1p1f1"
    (variant / ".mapfiles").mkdir(parents=True)
    (variant / ".mapfiles" / "a.v1.map").write_text("x")
    run_line(log, "2026-11-05", mapfile_loop(str(variant), log_dir=str(run_dir)))
    result = runner.invoke(etb.app, ["restart", "SIM01", "--from", "8", "--log", str(log)])
    assert result.exit_code == 0 and "restarted from step 8 (mapfiles); next: etb todo SIM01" in result.output
    (undo,) = todo_json(log, "SIM01")["undo"]
    assert undo.startswith(f"mv {variant}/.mapfiles {variant}/.mapfiles.before-")


def test_restart_from_8_moves_the_flat_mapfiles_of_before_to_the_variant_folders(tmp_path):
    """The first simulation: mapfiles in WORK/Mapfiles (old job), pre-tested; restart --from 8 for .mapfiles."""
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    (work / "Mapfiles").mkdir()
    (work / "Mapfiles" / "a.v1.map").write_text("x")
    run_line(log, "2026-11-05", ["esgmapfile", "make", "-p", "cmip7", "--directory", VARIANT, "--outdir",
                                 str(work / "Mapfiles"), "--max-processes", "16"])
    run_line(log, "2026-11-06", ["map2stac", f"{work}/Mapfiles", "--esgvoc-schema", "-o", f"{run_dir}/stac"])
    assert todo_json(log, "SIM01")["current"] == 10
    runner.invoke(etb.app, ["restart", "SIM01", "--from", "8", "--log", str(log)])
    info, s = steps(log)
    assert info["current"] == 8 and [s[i]["state"] for i in (8, 9, 10)] == ["next", "todo", "todo"]
    assert info["undo"] == [f"mv {work}/Mapfiles {work}/Mapfiles.before-{etb._now()[:10].replace('-', '')}"
                            "   # the old mapfiles, set aside"]
    assert info["command"] == etb.mapfile_loop_command("$PROJECT", str(run_dir), "8", "$DRS_SIMU")
    run_line(log, "2999-01-01", mapfile_loop(VARIANT, log_dir=str(run_dir)))   # the new mapfiles: undo done with
    info, s = steps(log)
    assert info["undo"] == [] and s[8]["state"] == "done" and info["current"] == 9


# --- progress (ETA) of steps 8 and 9 while they run ---

def drs_variant(tmp_path, datasets):
    """A variant folder: {dataset path: {version: number of files}}, plus a files/ folder esgmapfile skips."""
    variant = tmp_path / "drs" / "r1i1p1f1"
    for dataset, versions in datasets.items():
        for version, n in versions.items():
            vdir = variant / dataset / version
            vdir.mkdir(parents=True)
            for i in range(n):
                (vdir / f"f{i}.nc").write_text("x")
        (variant / dataset / "files" / "d1").mkdir(parents=True)
        (variant / dataset / "files" / "d1" / "ignored.nc").write_text("x")
    return variant


def esgmapfile_log(run_dir, name, success, error=0, age=None):
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / f"esgmapfile-{name}.log"
    log.write_text(":: COMMAND :: esgmapfile make\n:: INFO    :: Loading CV\n"
                   + ":: SUCCESS :: ds <-- /f.nc\n" * success + ":: ERROR   :: ds <-- /bad.nc\n" * error)
    if age is not None:
        os.utime(log, (time.time() - age,) * 2)


def running_mapfile_loop(log, run_dir, variant, minutes_ago=10, script=None):
    start = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    argv = ["sh", "-c", script or etb.MAPFILE_LOOP, "_", "cmip7", str(run_dir), "8", str(variant)]
    unfinished_run(log, argv, "map1", heartbeat_age=10, time=start)


def test_the_mapfiles_running_show_files_done_and_time_left(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    # 2 datasets: the latest version only (3 + 2 files), the older v1 and files/ not counted
    variant = drs_variant(tmp_path, {"glb/day/ta": {"v1": 4, "v2": 3}, "glb/mon/tas": {"v2": 2}})
    esgmapfile_log(run_dir, "old", success=99, age=3600)   # an earlier run's log
    esgmapfile_log(run_dir, "now", success=2, error=1)
    running_mapfile_loop(log, run_dir, variant)
    info, s = steps(log)
    assert s[8]["state"] == "running" and info["current"] == 8
    assert s[8]["detail"].endswith(": 3/5 files (60%), 1 failed, ~7 min left")


def test_less_than_a_minute_left_is_said_so():
    assert etb._duration(20) == "<1 min" and etb._duration(90) == "2 min" and etb._duration(7200) == "2.0 h"


def test_a_mapfile_loop_given_a_version_counts_that_version(tmp_path):
    log = tmp_path / "runs.jsonl"
    work, run_dir = linked_and_gated(tmp_path, log)
    variant = drs_variant(tmp_path, {"glb/day/ta": {"v1": 4, "v2": 3}})
    esgmapfile_log(run_dir, "now", success=0)
    script = etb.MAPFILE_LOOP.replace('"$n" ||', '"$n" --version 1 ||')
    running_mapfile_loop(log, run_dir, variant, script=script)
    assert steps(log)[1][8]["detail"].endswith(": 0/4 files (0%), starting (loading the vocabularies)")


def test_the_pre_test_running_shows_mapfiles_done_and_time_left(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    work, stac = mapped(tmp_path, log, monkeypatch)
    start = datetime.now(UTC) - timedelta(minutes=10)
    unfinished_run(log, ["map2stac", f"{work}/Mapfiles", "--esgvoc-schema", "-o", str(stac)], "stac1",
                   heartbeat_age=10, time=start.isoformat(timespec="seconds"))
    stac.mkdir(parents=True)
    summary = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "finished": False, "mapfiles": 40, "done": 10,
               "invalid": 1, "not_built": 0, "validated": True}
    (stac / etb.STAC_SUMMARY).write_text(json.dumps(summary))
    info, s = steps(log)
    assert s[9]["state"] == "running"
    assert s[9]["detail"].endswith(": 10/40 mapfiles (25%), 1 invalid, ~30 min left")
    (stac / etb.STAC_SUMMARY).write_text(json.dumps({**summary, "finished": True}))
    assert "mapfiles (" not in steps(log)[1][9]["detail"]   # a finished summary: no progress any more


def test_a_non_zero_exit_without_failed_file_is_said_so(tmp_path):
    """1pctCO2: shards ended non-zero while every file was done: not "some files failed"."""
    log = tmp_path / "runs.jsonl"
    plan = sharded_iteration(tmp_path, log)
    shard_run(log, tmp_path, plan, 1, 2, ["/f0.nc", "/f2.nc"], run_id="s1", exit_code=1)
    shard_run(log, tmp_path, plan, 2, 2, ["/f1.nc", "/f3.nc"], run_id="s2")
    _, s = steps(log)
    assert s[4]["detail"] == ("apply, fix iteration 1 — 4 files: changed 4 · nothing to change 0 · failed 0 — but 1 run "
                              "ended with exit 1, no failed file in the fixlogs: see the job logs")



def test_a_new_classify_after_a_rule_release_restarts_the_fixes(tmp_path, monkeypatch):
    """amip iteration 5: empty plan (exit 20); esgf-fix-tool 0.22.0 knows the rest: classify again (exit 10)."""
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    fixlog = tmp_path / "fixlog.dry-run.jsonl"
    fixlog.write_text("")
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(fixlog)], run_id="d1")
    assert steps(log)[1][4]["state"] == "failed"
    run_line(log, "2026-11-05", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    info, s = steps(log)
    assert s[3]["state"] == "done" and s[4]["state"] == "next"
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def facts_line(log, facts):
    """The facts etb run saves in the end record of the last run of the log."""
    lines = log.read_text().splitlines()
    end = json.loads(lines[-1])
    end["facts"] = facts
    log.write_text("\n".join(lines[:-1] + [json.dumps(end)]) + "\n")


def blocked_on_an_empty_plan(tmp_path, log, rules):
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=20)
    facts_line(log, {"rules": rules})
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    facts_line(log, {"plan": plan, "rules": rules, "files": 0})
    return plan


def test_a_blocked_fix_step_asks_for_a_recorded_classify(tmp_path, monkeypatch):
    """amip iteration 5: tb0 classify said exit 10 with the new image, but etb todo never saw it (tb0 records
    nothing) and gave tb0 again, in a circle. The look is recorded now; with the same rules, it changes nothing."""
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(etb, "_rules_digest", lambda: "R1")
    blocked_on_an_empty_plan(tmp_path, log, "R1")
    look = f"tb esgf-fix-tool classify {RUN_DIR}/qa_1/qa_result_*[0-9a-f].json --show 30"
    info, s = steps(log)
    assert s[4]["state"] == "failed" and info["command"] == look
    # the look, recorded, with the same rules: the empty plan still holds, no plan + dry run again (no loop)
    run_line(log, "2026-11-04", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json", "--show", "30"], exit_code=20)
    facts_line(log, {"rules": "R1"})
    info, s = steps(log)
    assert s[4]["state"] == "failed" and "the plan is empty" in s[4]["detail"] and info["command"] == look
    # a new image, new rules: classify (recorded) says exit 10, the plan of the old rules is past
    monkeypatch.setattr(etb, "_rules_digest", lambda: "R2")
    run_line(log, "2026-11-05", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json", "--show", "30"], exit_code=10)
    facts_line(log, {"rules": "R2"})
    info, s = steps(log)
    assert s[3]["state"] == "done" and s[4]["state"] == "next"
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def test_a_plan_written_with_other_rules_is_written_again(tmp_path, monkeypatch):
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    facts_line(log, {"plan": plan, "rules": "R1", "files": 4})
    fixlog = tmp_path / "fixlog.dry-run.jsonl"
    fixlog.write_text(json.dumps({"etb_run_id": "d1", "file": "/f0.nc", "status": "done", "dry_run": True,
                                  "steps": [{"changed": True}]}) + "\n")
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(fixlog)], run_id="d1")
    monkeypatch.setattr(etb, "_rules_digest", lambda: "R1")
    info, s = steps(log)
    assert s[4]["state"] == "next" and "now for real" in s[4]["detail"]
    monkeypatch.setattr(etb, "_rules_digest", lambda: "R2")              # a new image: the dry run is past
    info, s = steps(log)
    assert s[4]["state"] == "next" and "written with other rules (R1, this image: R2)" in s[4]["detail"]
    assert info["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"


def test_etb_run_saves_the_facts_of_a_plan_and_an_apply(tmp_path):
    plan = tmp_path / "fixplan_1.json"
    plan.write_text(json.dumps({"rules_digest": "R1", "files": {"/a.nc": [], "/b.nc": []}}))
    assert etb._facts(["esgf-fix-tool", "plan", "r.json", "-o", "fixplan_1.json"], str(tmp_path), "x") == {
        "plan": str(plan), "rules": "R1", "files": 2}
    assert etb._facts(["esgf-fix-tool", "plan", "r.json", "-o", "fixplan_1.json"], str(tmp_path), "x", 2) == {}
    fixlog = tmp_path / "fixlog.jsonl"
    fixlog.write_text("".join(json.dumps(r) + "\n" for r in (
        {"etb_run_id": "a1", "file": "/a.nc", "status": "done", "steps": [{"changed": True}]},
        {"etb_run_id": "a1", "file": "/b.nc", "status": "failed", "error": {"message": "Unreviewed x"}})))
    facts = etb._facts(["esgf-fix-tool", "apply", "fixplan_1.json", "--fixlog", "fixlog.jsonl"], str(tmp_path), "a1")
    assert facts["rules"] == "R1" and facts["files"] == 2
    assert facts["summary"] == {"change": 1, "nothing": 0, "refused": 1} and "Unreviewed x" in facts["reasons"]
    assert etb._facts(["esgqa", "-o", "x"], str(tmp_path), "q") == {}
    classify_facts = etb._facts(["esgf-fix-tool", "classify", "r.json"], str(tmp_path), "c")
    assert set(classify_facts) == {"rules"}


def test_a_job_submitted_and_not_started_is_in_progress(tmp_path, monkeypatch):
    """amip: the apply job was waiting in the queue, etb todo still gave its command: run it twice?"""
    log = tmp_path / "runs.jsonl"
    for name, value in JOBS.items():
        monkeypatch.setenv(name, value)
    plan = sharded_iteration(tmp_path, log, total=0)
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"], exit_code=10)
    Path(plan).write_text(json.dumps({"files": {"/f0.nc": []}}))
    run_line(log, "2026-11-03", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_1/r.json", "-o", plan])
    assert steps(log)[0]["command"] == "DRYRUN=1 SIMU=SIM01 SHARDS=auto bash /s/apply-job.sh"
    now = datetime.now(UTC).replace(microsecond=0)
    run_dir = tmp_path / "_runs" / "SIM01"
    run_dir.mkdir(parents=True)
    submitted = run_dir / etb.SUBMITTED   # next to the shared log, where etb_msub writes
    submitted.write_text(json.dumps({"time": now.isoformat(), "job_id": "6378634", "name": "apply1-SIM01",
                                     "simu": "SIM01"}) + "\n")
    info, s = steps(log)
    assert s[4]["state"] == "running" and "waiting in the queue: 6378634" in s[4]["detail"]
    assert info["command"] == "" and info["next"].startswith("IN PROGRESS")
    # the job started: its run is in the log, the submission is past
    run_line(log, "2999-01-01", ["esgf-fix-tool", "apply", plan, "--only-under", WORK, "--dry-run",
                                 "--fixlog", str(tmp_path / "fixlog.dry-run.jsonl")], run_id="d1")
    assert "queue" not in steps(log)[1][4]["detail"]
    # forgotten after QUEUED_DAYS (cancelled, never started)
    old = (now - timedelta(days=etb.QUEUED_DAYS)).isoformat()
    submitted.write_text(json.dumps({"time": old, "job_id": "1", "name": "repack1-SIM01"}) + "\n")
    assert "queue" not in steps(log)[1][5]["detail"]


def test_the_copy_job_submitted_and_not_started_is_in_progress(tmp_path):
    """1pctCO2-bgc: the copy job was waiting in the queue, etb todo still gave it: no copied milestone, no WORK yet."""
    log = tmp_path / "runs.jsonl"
    log.write_text("")
    run_dir = tmp_path / "_runs" / "SIM01"
    run_dir.mkdir(parents=True)
    now = datetime.now(UTC).replace(microsecond=0)
    (run_dir / etb.SUBMITTED).write_text(json.dumps({"time": now.isoformat(), "job_id": "6379488",
                                                     "name": "dsync-SIM01", "simu": "SIM01"}) + "\n")
    info, s = steps(log)
    assert s[1]["state"] == "running" and "waiting in the queue: 6379488" in s[1]["detail"]
    assert info["command"] == "" and info["next"].startswith("IN PROGRESS")


def test_the_copy_job_started_failed_or_ended(tmp_path):
    """1pctCO2-bgc: the copy job stopped at once (no SRC), nothing in the run log: etb todo gave it again, silent."""
    log = tmp_path / "runs.jsonl"
    log.write_text("")
    run_dir = tmp_path / "_runs" / "SIM01"
    run_dir.mkdir(parents=True)
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    submitted = run_dir / etb.SUBMITTED
    line = lambda **r: json.dumps({"time": now, "job_id": "6379488", "simu": "SIM01", **r}) + "\n"  # noqa: E731
    submitted.write_text(line(name="dsync-SIM01") + line(event="started"))
    info, s = steps(log)
    assert s[1]["state"] == "running" and "6379488 started" in s[1]["detail"] and info["command"] == ""
    submitted.write_text(submitted.read_text() + line(event="ended", exit_code=1))
    info, s = steps(log)
    assert s[1]["state"] == "failed" and "exit code 1 before recording anything" in s[1]["detail"]
    assert info["command"] == "tb etb copy $SRC $WORK --only $COPY_ONLY"   # given again, once the cause is fixed
    submitted.write_text(line(name="dsync-SIM01") + line(event="started") + line(event="ended", exit_code=0))
    info, s = steps(log)   # a preview (DRYRUN=1): nothing to show
    assert s[1]["state"] == "next" and info["command"] == "tb etb copy $SRC $WORK --only $COPY_ONLY"


def test_the_copy_without_src(tmp_path, monkeypatch):
    """1pctCO2-bgc: etb-env.sh found no single source folder, SRC empty: the copy would copy nothing."""
    log = tmp_path / "runs.jsonl"
    log.write_text("")
    monkeypatch.setenv("ETB_SIMU", "SIM01")
    monkeypatch.setenv("ETB_SRC", "")
    info, s = steps(log)
    assert "SRC not set" in s[1]["detail"] and info["command"].startswith("ls -d ")
    assert info["command"].endswith("/*/IGCM_OUT/*/PROD/*/SIM01")
    monkeypatch.setenv("ETB_SIMU", "OTHER")   # the shell is on another simulation: its SRC says nothing of this one
    assert steps(log)[0]["command"] == "tb etb copy $SRC $WORK --only $COPY_ONLY"
    monkeypatch.setenv("ETB_SIMU", "SIM01")
    monkeypatch.setenv("ETB_SRC", "/ccc/src/SIM01")
    assert steps(log)[0]["command"] == "tb etb copy $SRC $WORK --only $COPY_ONLY"


def test_a_fix_on_the_drs_files_after_the_final_gate(tmp_path, monkeypatch):
    """FT-1pctCO2-CO2conc-01: linked, classify --final exit 20 (6 sector labels), fixed on the DRS files with
    apply --break-hardlinks: the final QA again (the old one set aside); not a QA-loop fix, no false warning."""
    log, drs = tmp_path / "runs.jsonl", "/data/drs/MIP-DRS7/CMIP7/CMIP/IPSL/M/1pctCO2/r1i1p1f1"
    monkeypatch.setenv("ETB_JOB_FINAL_QA", "SIMU={simu} FINAL=1 ccc_msub /s/qa-job.sh")
    copied(log)
    run_line(log, "2026-11-02", ["esgqa", "-o", f"{RUN_DIR}/qa_1", WORK])
    run_line(log, "2026-11-02", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_1/r.json"])
    run_line(log, "2026-11-03", ["esgf-fix-tool", "apply", "p.json", "--only-under", WORK])
    milestone_line(log, "SIM01", "fixed", "2026-11-03")
    run_line(log, "2026-11-04", ["esgdrs", "make", "upgrade", "--root", "/data/drs", "--link", WORK])
    milestone_line(log, "SIM01", "linked", "2026-11-04")
    run_line(log, "2026-11-05", ["esgqa", "-b", "/files/", "-o", f"{RUN_DIR}/qa_final", drs])
    run_line(log, "2026-11-05", ["esgf-fix-tool", "classify", f"{RUN_DIR}/qa_final/r.json", "--final"], exit_code=20)
    plan = f"{RUN_DIR}/fixplan_final.json"
    run_line(log, "2026-11-06", ["esgf-fix-tool", "plan", f"{RUN_DIR}/qa_final/r.json", "--final", "--only-rule",
                                 "C105", "--break-hardlinks", "-o", plan])
    run_line(log, "2026-11-06", ["esgf-fix-tool", "apply", plan, "--only-under", drs, "--break-hardlinks",
                                 "--fixlog", f"{RUN_DIR}/fixlog_final.jsonl"])
    info, s = steps(log)
    assert s[4]["state"] == "done" and s[4]["date"] == "2026-11-03"     # the loop's apply, not the DRS fix
    assert s[7]["state"] == "next" and s[7]["detail"].startswith("fixed on the DRS files")
    assert info["command"] == (f"mv {RUN_DIR}/qa_final {RUN_DIR}/qa_final.before-{etb._today():%Y%m%d} && "
                               "SIMU=SIM01 FINAL=1 ccc_msub /s/qa-job.sh")
    assert info["warnings"] == []
    # restart --from 7 (what was done by hand): 'fixed' and 'linked' keep their evidence, from before the restart
    milestone_line(log, "SIM01", "restarted", "2026-11-07", from_step=7)
    info, s = steps(log)
    assert s[7]["state"] == "next" and info["warnings"] == []


def test_a_trailing_slash_in_the_simulation_name(tmp_path):
    """CM6-ESMCO2-FT-pi.01: SIMU=CM6-ESMCO2-FT-pi.01/ (tab completion). etb copy recorded 'copied' under the name of
    WORK, without the /; etb todo SIMU/ looked for 'CM6-ESMCO2-FT-pi.01/' and gave the copy again."""
    log = tmp_path / "runs.jsonl"
    milestone_line(log, "SIM01", "copied", "2026-11-01", src="/ccc/src/SIM01", work="/data/work/SIM01", files=5042)
    data = json.loads(runner.invoke(etb.app, ["todo", "SIM01/", "--log", str(log), "--json"]).output)
    assert data["simu"] == "SIM01" and data["steps"][0]["state"] == "done"


def test_the_repack_shards_show_their_progress_and_time_left(tmp_path):
    """Repack jobs take hours: like the fix, files and data done (repack-job.sh's .done next to each shard's list)
    and the time left of the slowest shard."""
    log, work = tmp_path / "runs.jsonl", tmp_path / "work"
    work.mkdir()
    copied(log)
    started = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()
    for k, files in ((1, {"a.nc": 300, "b.nc": 100}), (2, {"c.nc": 200, "d.nc": 200})):
        for name, size in files.items():
            (work / name).write_bytes(b"x" * size)
        listed = tmp_path / f"repack.list.shard-{k}of2"
        listed.write_text("".join(f"{work / n}\n" for n in files))
        (tmp_path / f"repack.done.shard-{k}of2").write_text(f"{work / next(iter(files))}\n")   # the biggest first
        run_id = f"r{k}"
        argv = ["sh", "-c", "list=$1 cores=$2 option=$3 done=$4; xargs ... cmip7repack ...", "_", str(listed), "16",
                "-o", str(listed).replace(".list", ".done"), "-z", "2", f"{RUN_DIR}/x"]
        with log.open("a") as out:
            out.write(json.dumps({"run_id": run_id, "time": started, "event": "start", "argv": argv}) + "\n")
        beat = etb._alive_dir(log) / run_id
        beat.parent.mkdir(exist_ok=True)
        beat.touch()
    s = steps(log)[1]
    assert s[5]["state"] == "running"
    # shard 1: 300 of 400 bytes in 1 h -> 20 min left; shard 2: 200 of 400 -> 1 h left: the slowest one
    assert s[5]["detail"].endswith(": 2/4 files, 62% of the data, ~1.0 h left")
