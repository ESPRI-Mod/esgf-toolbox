# esgf-toolbox

Docker image bundling ESGF climate data tools for pre-publication workflows. Designed for offline or air-gapped environments (HPC clusters) where installing Python packages is not practical.

## Tools included

| Tool | Purpose |
|---|---|
| [compliance-checker](https://github.com/ioos/compliance-checker) + [cc-plugin-wcrp](https://github.com/WCRP-CMIP/cc-plugin-wcrp) | QA/QC validation of netCDF files against CMIP7, CMIP6, CORDEX-CMIP6 standards |
| [esgprep](https://github.com/ESGF/esgf-prepare) (esgdrs + esgmapfile) | Organize files into DRS directory trees and generate ESGF mapfiles |
| [cmip7-repack](https://github.com/WCRP-CMIP/cmip7-repack) | Rechunk and compress CMIP7 netCDF4 files to meet packing requirements |
| [esgvoc](https://github.com/ESPRI-Mod/esgvoc) | ESGF controlled vocabularies (pre-downloaded for offline use) |
| [esgf-qa](https://pypi.org/project/esgf-qa/) (esgqa) | Run compliance-checker QA over a whole directory tree, with parallel runs and resumable results |
| [esgf-fix-tool](https://github.com/ESPRI-Mod/esgf-fix-tool) | Fix CMIP7 files from an esgqa report with reviewed rules (classify → plan → apply) |
| [esg-publisher](https://github.com/ESGF/esg-publisher) (esgcet: esgpublish, esgunpublish…) | The ESGF publisher, whole. `map2stac` (below) runs its code to build and check STAC items offline |

Pre-installed vocabulary snapshots: `universe@latest`, `cmip6@latest`, `cmip6plus@latest`, `cmip7@latest`, `cordex-cmip6@latest`.

esgf-fix-tool is installed from the wheel of its latest [GitHub release](https://github.com/ESPRI-Mod/esgf-fix-tool/releases)
(`make build ESGF_FIX_TOOL_VERSION=v0.1.0` to choose one).

esg-publisher is installed from its latest [PyPI release](https://pypi.org/project/esgcet/) (the `esgcet` package;
`make build ESGCET_VERSION=5.5.4` to choose one). `make build` asks PyPI for the latest release, so a new release
of the publisher is picked up by the next build, with no change here: the image carries the publisher as it is,
nothing of it is copied or rewritten in this repository.

The latest CF Standard Name Table is downloaded at build time to `/opt/cf/cf-standard-name-table.xml` (`$CF_STANDARD_NAME_TABLE`).

## Image variants

A single `Dockerfile` builds both variants as separate targets, so they always ship the same tools and vocabularies.

| Variant | Target | Compressed (`make save`) | Uncompressed (`docker images`) | Description |
|---|---|---|---|---|
| `latest` | `latest` (default) | ~247 MB | ~817 MB | Includes the `uv` package manager. Use this if you need to install additional Python packages inside the container. |
| `slim` | `slim` | ~226 MB | ~764 MB | No `uv`, no `__pycache__`, no type stubs (but globus_sdk's, which it reads at runtime). Use this for production deployment. |

Both variants drop the test suites bundled inside Python packages. Tools are available directly on `$PATH` via the activated venv.

Build either with:

```bash
make build                  # latest
make build VARIANT=slim     # slim
```

`VARIANT` also applies to `make test`, `make run` and `make save`.

## What's inside a build

Every build installs the **latest** release of each tool, vocabulary and the CF table; nothing is pinned. Docker
reuses cached layers from earlier builds, though: a plain `make build` only re-resolves what changed (for example a
new esgf-fix-tool release). Use `make build FRESH=1` to rebuild every layer and get the latest of everything.

The build records what it got in `/app/VERSIONS.json`:

```bash
make versions                                     # from the host
esgf-toolbox-versions                             # inside the container
esgf-toolbox-versions --json                      # full manifest, including every Python package
esgf-toolbox-versions --live                      # compare with what is installed now (exit 1 on drift)
```

```text
esgf-toolbox  build_id 03c6932c11fe  variant slim  commit 5341c26  built 2026-11-12T10:29:13Z

Tools
  esgvoc               7.2.0
  cc-plugin-wcrp       2.4.0b3
  ...
Controlled vocabularies (esgvoc)
  cmip7                2.5.6  (registry)
  ...
CF standard name table  version 95  (2026-09-16T04:56:46Z)
```

The manifest covers the main tools, all Python packages, the esgvoc vocabularies (version and checksum), the CF
standard name table, and the system netCDF/HDF5/udunits libraries. `build_id` is a hash of those contents only:
two builds with the same `build_id` contain the same versions, and a new `build_id` means something changed. The
git commit and build date are recorded alongside, and as OCI labels (`docker inspect`).

## Run log (`etb`)

`etb` keeps a record of what was run with the image, to be able to tell later what was done, with which versions:

```bash
etb run --note "QA iteration 1" -- esgqa -o qa_out /data      # run any tool through etb
etb run -- esgf-fix-tool classify qa_out/qa_result_*.json
etb log                                                        # what was run here
etb log --json                                                 # one JSON object per run
etb versions                                                   # same as esgf-toolbox-versions
```

```text
e758fd3fa608  2026-11-12T11:06:37+00:00  nonzero       exit 20      1s  build b869d957a5e5  esgf-fix-tool classify ...
e97fa5e52128  2026-11-12T11:06:38+00:00  ok            exit 0       2s  build b869d957a5e5  esgdrs --help
```

Each run appends to `./etb-runs.jsonl` in the working directory (`--log PATH` or `$ETB_LOG` to change it; it must be
on a mounted volume to outlive the container). A run records its command line, working directory, user, host, the
package and version providing the command, the image `build_id` (which links to `etb versions`), timings and exit
code. A `start` record is written before the command, so a run killed by a job time limit still leaves a trace
(`no_end_record`). `etb run` exits with the command's own exit code, so scripts can keep using it, and passes
`ETB_RUN_ID` to the command. If the log cannot be written, nothing is run.

### Where each simulation stands (`etb copy`, `etb done`, `etb todo`, `etb reopen`)

The same log records workflow milestones, so the team knows what was already done for each simulation and when
its source can be removed. Point `$ETB_LOG` at one shared file in the work directory.

```bash
etb copy $SRC $WORK                 # copy a simulation to the shared work directory -> milestone "copied"
etb copy $SRC $WORK --only CMIP7    # only SRC/CMIP7 -> WORK/CMIP7 (not MONITORING/...); may be repeated
etb done $SIMU fixed                # QA clean, repacked
etb done $SIMU linked               # hard-linked into the DRS (esgdrs --link)
etb done $SIMU published
etb done $SIMU src-removed          # after rm -r $SRC
etb todo                            # one line per simulation that needs something now
etb todo $SIMU                      # that simulation, step by step
etb todo --later                    # published, waiting for the delay before rm SRC
etb todo --all                      # every simulation, finished ones included
etb reopen $SIMU --note "v2: ..."   # a new version: steps 3-11 start again from now
etb abandon $SIMU [--delete]        # drop it (wrong simulation...); --delete removes WORK and RUN
etb restart $SIMU --from N         # start again from step N: 1 copy, 3 QA, 5 repack, 6 DRS, 7 final QA, 8 mapfiles
```

```text
CM6-ESMCO2-FT-amip-r1            ✓✓✗✗·······  BLOCKED   step 4 fix: fix iteration 4: dry run done, nothing would change — 75 files: would c…
CM6-ESMCO2-FT-hist.02            ✓✓⧗········  RUNNING   step 3 QA: QA iteration 1 running since 2026-11-27 15:20
FT-1pctCO2-CO2conc-01            ✓✓✓✓▶······  TO DO     step 5 repack: preview first (-x), as jobs
  details, commands and warnings: etb todo <SIMU>
(+ 1 waiting for the delay: etb todo --later; 0 done or abandoned: etb todo --all)
```

Without a simulation, `etb todo` is the summary: one line per simulation, its steps, one word for where it stands
(RUNNING, DEAD, BLOCKED, TO DO, WAITING) and the current step, cut to the terminal's width; a simulation with
warnings says how many (`[2 warnings]`). The commands and the warnings themselves are in `etb todo <SIMU>`.
Among the warnings: NetCDF files directly in `WORK/CMIP7/`, out of the source's realm folders (`ATM/`, `OCE/`,
`SRF/`…): the rules limited to a realm do not apply to them, and the final QA cannot tell their realm from WORK. A
`mv` back into their folder keeps the DRS hard links.

In `etb todo <SIMU>`, under the steps, is the command to run next, ready to copy-paste. It names that simulation's own SRC, WORK
and RUN (`<work dir>/_runs/SIMU`), since the shell's `$WORK` may be another simulation's, writes out the QA tests
(`-t wcrp_cmip7:1.0 -t cf:1.11`, right even without `etb-env.sh`), and uses `$PROJECT`, `$DRS_ROOT`, `$VERSION`,
`$DRS_SIMU`, `$COPY_ONLY` from `etb-env.sh`. A preview moves it on to the
real command (deduplicate and apply `--dry-run`, `cmip7repack -x`, `esgdrs make tree`). After a failed or dead
run, it is that run again, or a look at what failed (`classify --show 30`, the failed lines of the log).

With esgf-fix-tool >= 0.8.0, the QA step also shows what `classify` said, from the summary it leaves next to the
report (`<report>.classify.json`), the blocking findings by what the rules say:
`8625 blocking: rule + fix 960 · no rule 7619 · rule, no fix 30 · review 12 · upstream 16 · known checker errors 31`.
"Rule + fix" only means a rule has a fix for the message: whether the fix goes through on the files, only the dry
run of the fix step tells. When the decision is `new_rule` (20), `blocked_upstream` (21) or `checker_error` (40),
the QA step stays ✗ but the next action is the fix step: what the tool knows how to fix can go on meanwhile (not
after `no_change` (30): the fixes did not work).

Once the dry run is done, the fix step says what it found per file of the plan, with the main reasons for refusing:
`75 files: would change 12 · nothing to change 0 · refused 63 (45 Unreviewed climatological time semantics · …)`.
When nothing would change (every known fix refused on its files), it does not suggest the real apply: the step is ✗,
"a decision or a rule is needed", with `classify --show 30` to see what is left.

The look at a blocked QA (`tb esgf-fix-tool classify … --show 30`) is recorded like any classify: with a new image
(new rules), what it says is what `etb todo` goes on with. `etb run` saves in the end record of a classify, a plan
and an apply what they established (`"facts"`): the digest of the rules (`etb rules-digest` prints the image's),
the plan written (its rules, its number of files), what an apply or its dry run did file by file. With these:

- a classify with the same rules as the plan already written keeps that plan and its dry runs: looking again at a
  blocked QA changes nothing, no loop;
- a plan written with other rules than the image's (an older esgf-fix-tool) does not count, nor its dry runs: the
  fix step asks for a new plan and dry run; `apply-job.sh` with `SHARDS` writes the plan again in that case (and when
  it is empty), unless `RESUME=1`.

Older runs, without facts, are read as before (the plan file itself).

Heavy steps can be suggested as jobs instead, so they don't run on a login node: when `$ETB_JOB_QA`,
`$ETB_JOB_APPLY` or `$ETB_JOB_COPY` is set (inside the image), `etb todo` suggests it, with `{simu}` replaced by
the simulation name:

- `ETB_JOB_QA`: QA on WORK (iteration N, N+1, or resuming a dead one);
- `ETB_JOB_APPLY`: the fix step, `DRYRUN=1 <job>` first (the job writes the plan if needed), then `<job>`;
  also after a dead apply;
- `ETB_JOB_APPLY_SHARDS`: the same over several jobs, suggested instead of `ETB_JOB_APPLY` for the dry run and
  the real apply (e.g. `SIMU={simu} SHARDS=auto bash /path/apply-job.sh`, run on the login node: it writes the
  plan if needed and submits the shards). A dry run, like a real apply, is done when all its shards are; a shard
  that was killed, failed or never ran is suggested again on its own (`DRYRUN=1 SHARD=k/K <ETB_JOB_APPLY>`);
- `ETB_JOB_COPY`: the copy; the job ends with the `etb copy` check, which records the milestone `copied`;
- `ETB_JOB_STAC`: the pre-test publication (step 9, `map2stac` on the mapfiles); also after a dead one.

A site's environment script sets them, e.g. `ETB_JOB_QA='SIMU={simu} ccc_msub -r qa-{simu} /path/qa-job.sh'`.

A job waiting in the queue is not in the run log yet (its run starts with the job). So that `etb todo` does not
give its command again, the submission may write one line in `RUN/submitted.jsonl` (`{"time": "<UTC ISO>",
"job_id": …, "name": "<-r name>", "simu": …}`); on TGCC, `etb_msub` (etb-env.sh) does it for the commands above.
The step then shows as in progress, "waiting in the queue", until a run of the simulation starts (forgotten after
two days: a cancelled job). The step is found from the job name: `dsync`, `qa`, `apply`, `repack`, `qafinal`,
`mapfile`, `stac`. In the job, etb-env.sh adds `{"event": "started", "job_id": …}` and, at its end,
`{"event": "ended", "exit_code": …}`: a job started with nothing recorded yet (the copy job's dsync, before its check)
shows as in progress, and one that ended with an error before recording anything (e.g. `SRC not set`) as failed,
its log to read and its command given again. The file is `<dir of the shared log>/_runs/SIMU/submitted.jsonl`, known
before the copy too.

Step 1 needs `SRC`: when `tb0` passes the shell's `SIMU` and an empty `SRC` (`ETB_SIMU`, `ETB_SRC`: etb-env.sh found
0 or several source folders), `etb todo` lists the candidates instead of giving the copy.

When there is more than one way to go on, `etb todo` puts each command under its title, the usual one last (the
line to copy when all is normal):

```text
  -> step 4 fix: fix iteration 1: meanwhile, the fixable findings: plan + dry run, as jobs
     if you decide to go on (your call):
       DRYRUN=1 SIMU=… SHARDS=auto bash …/repack-job.sh
     without a job (a short step, on the login node):
       tb esgf-fix-tool plan …/qa_1/qa_result_*[0-9a-f].json -o …/fixplan_1.json && tb esgf-fix-tool apply … --dry-run …
     next, if everything is normal:
       DRYRUN=1 SIMU=… SHARDS=auto bash …/apply-job.sh
```

"Without a job": the same step on the login node, for a short step (a few files: a job and its cores would take
longer to get than the step itself). "If you decide to go on": when the QA is blocked (classify exit 20, 21, 40…)
and the operator decides the rest can wait (files held out of WORK, an upstream finding), the next step. Step 3 stays
✗ as a reminder; once something of steps 5-9 is in the log, `etb todo` follows from there.

While `apply` runs (or after it stopped), the fix step shows how far it got, e.g. `1240/3033 files (41%),
3 failed, ~2.3 h left`: the files of its plan, against the lines of its fixlog that carry its own `etb_run_id`
(so a resubmitted run does not count the lines of an earlier one). Same for a dry run. Once it is done, what
went well and what went wrong, file by file: `3034 files: changed 2980 · nothing to change 40 · failed 14 (14
Unreviewed cell_methods for temperature …): the failed files come back in the next QA`. A run that ended non-zero
while no file failed in the fixlogs is said so (`— but 1 run ended with exit 1, no failed file in the fixlogs: see
the job logs`), rather than "some files failed".

With esgf-fix-tool >= 0.7.0, a plan can be finished with `apply --resume` or split over K jobs with `--shard k/K`.
`etb todo` takes every apply run of the fix iteration together: the progress adds up the shards and resumes
(the latest record of a file wins); the step is done once the whole plan ran, or every shard of the latest split
did; until then it suggests the missing shard, or resuming the dead one (`--shard k/K --resume
'<RUN>/fixlog*.jsonl'`, or `SHARD=k/K RESUME=1 <job>` with `$ETB_JOB_APPLY`). Shards skip the automatic ATM/SRF
deduplication: step 2 covers it.

```text
$ etb todo CM6-ESMCO2-FT-esm-pi.01
CM6-ESMCO2-FT-esm-pi.01   (last milestone copied 2026-11-02)
  ✓ 1 copy                     2026-11-02  copied, 900 files
  ✓ 2 deduplicate              2026-11-03  deduplicate (exit 0)
  ✗ 3 QA                       2026-11-06  iteration 2: classify exit 20, new_rule: rule or review needed, PR on esgf-fix-tool
  ✓ 4 fix                      2026-11-05  apply, fix iteration 1 (exit 0)
  · 5 repack
  · 6 DRS
  · 7 final QA
  · 8 mapfiles
  · 9 pre-test publication
  · 10 publication
  · 11 rm SRC
  -> step 3 QA: iteration 2: classify exit 20, new_rule: rule or review needed, PR on esgf-fix-tool
     tb esgf-fix-tool classify /ccc/work/.../_runs/CM6-ESMCO2-FT-esm-pi.01/qa_2/qa_result_*[0-9a-f].json --previous /ccc/work/.../_runs/CM6-ESMCO2-FT-esm-pi.01/qa_1/qa_result_*[0-9a-f].json --show 30
```

`✓` done, `▶` next, `⧗` running, `†` dead, `✗` failed or blocked, `–` skipped (a later milestone was recorded
anyway), `…` waiting for the delay, `·` not yet. The steps are read from the milestones and from the commands
recorded in the log: 1 copy, 2 deduplicate, 3-4 the QA -> fix loop (iteration number, `classify` decision; done when `classify`
exits 0), 5 repack (the real run as `$ETB_JOB_REPACK` when set, files in parallel; with `$ETB_JOB_REPACK_SHARDS`, e.g. `SIMU={simu} SHARDS=auto bash /path/repack-job.sh`, the preview `DRYRUN=1 …` and the real run over several jobs, followed together; then the packing check, `CHECK=1 …` or `check_cmip7_packing` on every file, which lists the
files not packed in `<RUN>/repack-check.failed*` and suggests repacking them again, `AGAIN=1 <ETB_JOB_REPACK>`, then
checking again: the milestone only once the check passes), 6 esgdrs, 7 the final QA gate on the version directories of the DRS (`esgqa -b /files/`; `classify --final` exits 0; `$ETB_JOB_FINAL_QA` for a job), 8 the mapfiles (one per dataset, in the DRS,
in a hidden folder of each variant folder: `<variant>/.mapfiles/<dataset id>.v<version>.map`; `$ETB_JOB_MAPFILE` for
a job; see below), 9 the pre-test publication (below), 10 publication, 11 rm SRC. Previews never count (`--dry-run`, `esgdrs make tree`,
`cmip7repack -x`). A command belongs to a simulation when it names its WORK directory or a path with the
simulation name as a whole component (`$RUN/qa_1/...`). Something running or dead comes first in the next action.

Step 8 runs esgmapfile once per variant folder of the simulation (`$DRS_SIMU`, one per activity), with
`--outdir <variant>/.mapfiles` and `--log <RUN>`, as one recorded command (`tb sh -c '…for d; do esgmapfile make …;
done…' _ $PROJECT <RUN> 8 $DRS_SIMU`): one exit code for them all, and the RUN folder it names tells `etb todo` whose
it is (the DRS paths do not name the simulation). esgmapfile skips dot folders when it scans, so `.mapfiles` is never
taken for data. While it runs, the step shows how far it got, e.g. `1240/2994 files (41%), ~25 min left`: the
lines of its esgmapfile logs in RUN (one per file) against the files of the latest version of each dataset of those
folders. Once done, it counts the mapfiles in those folders. Mapfiles made before, flat in `<WORK>/Mapfiles` by a
plain `esgmapfile make --outdir`, are still understood.

Step 9, the pre-test publication, runs `map2stac` (see "STAC item check" below) on those `.mapfiles` folders: the STAC
items the publication will send, built by the publisher's own code and validated against the schema esgvoc
generates for the project (`--esgvoc-schema`, as `esgvoc schema cmip7` does), offline, in `<RUN>/stac`. As a job
when `$ETB_JOB_STAC` is set, with the same command without a job under it:

```text
  -> step 9 pre-test publication: build the STAC items from the mapfiles (<variant>/.mapfiles), validate them against the esgvoc schema (offline)
     without a job (a short step, on the login node):
       tb map2stac <variant>/.mapfiles --data-node $ESGF_DATA_NODE --data-root $DRS_ROOT=$ESGF_DATA_ROOT --esgvoc-schema -o <RUN>/stac
     next, if everything is normal:
       SIMU=… etb_msub … -r stac-… stac-job.sh
```

map2stac rewrites its summary (`<RUN>/stac/map2stac.json`) after each mapfile, so while it runs the step shows
`12/40 mapfiles (30%), 1 invalid, ~6 min left`. Once done, the step says what map2stac found, from that summary:
`STAC items: 41 valid, 0 invalid`. Items not valid (exit 1) or mapfiles that could not be made into an item (exit
3) block it (✗), with the command that shows which and why. Mapfiles made again after it make it to do again; a run
without `--esgvoc-schema` (built, not validated) too. `$ESGF_DATA_NODE` and `$ESGF_DATA_ROOT` (the data node, and
the THREDDS dataroot name of `$DRS_ROOT`) only change the asset links of the items, not the validation.

Running or dead: `etb run` and `etb copy` touch a heartbeat file (`.etb-runs.jsonl.alive/<run_id>`, next to the
log) every minute while they run, and remove it at the end. A run with no end record and a heartbeat less than
5 minutes old is running; otherwise it is dead (killed without notice, e.g. at a job time limit): run it again.

`etb abandon` and `etb restart` clean up a simulation, for example after finding the wrong one was copied, or
data that must not be published. The log is append-only, so they record a milestone instead of erasing anything:

```bash
etb abandon $SIMU --note "why"            # etb todo no longer lists it (--all still does); files kept
etb abandon $SIMU --delete                # also remove its WORK and RUN (<work dir>/_runs/SIMU, or --run DIR)
etb restart $SIMU --from 1 --delete       # start again from the copy: WORK and RUN removed, then etb copy again
etb restart $SIMU --from 3 --delete       # start again from QA: qa_*, fixplan_*, fixlog* removed, WORK kept
etb restart $SIMU --from 5 --note "why"   # start again from the repack (6: the DRS, 7: the final QA, 8: the mapfiles)
```

Steps 2-5 change WORK in place, so going back before them means a fresh copy (`--from 1`); `--from 3` keeps
fixes already applied (it warns). SRC is never touched; a directory is only removed if it is named after the
simulation and is not, or does not contain, the source. Both refuse `--delete` once the simulation was linked into
the DRS, and `restart --from 1|3` refuses a linked simulation: for a new version, use `etb reopen`.

`restart --from 5|6|7|8` keeps the steps before N (the QA loop stays done) and starts again from the repack, the
DRS, the final QA or the mapfiles: a repack to redo, a DRS made too early. What the later steps left on disk is not
removed by etb: until each step is redone, `etb todo SIMU` gives the commands first ("first undo what the later steps
left"; `UNDO` in the summary):

```text
test -z "$(find <its DRS directories> -type f -links 1 | head -1)" && rm -rf <its DRS directories>
mv <RUN>/qa_final <RUN>/qa_final.before-<date>
mv <variant>/.mapfiles <variant>/.mapfiles.before-<date>   # each variant folder the mapfiles went to
```

The DRS of the simulation (`<root>/MIP-DRS7/CMIP7/*/*/<source>/<experiment>/<variant>`, the root from its
`esgdrs make upgrade`) is only removed while every file there still has its WORK link: a file with a single link
would be the only copy of its data. Refused once published (unpublish it on ESGF first, then `etb reopen`).

`etb reopen` is for a new version of a published simulation (a fix with `apply --break-hardlinks`): from then on,
steps 3-11 only count what happens after it, so the old QA, DRS and publication no longer show as done. copy,
deduplicate and `src-removed` are kept.

`etb copy` is safe to run again: a file already in WORK with the same size is kept, one with a different size is
reported and left alone (exit 1, no milestone), and each file is written under a temporary name then renamed, so an
interrupted copy never leaves a truncated file. Running it again on a copied simulation says who copied it and when.
`etb todo --months N` changes the delay after publication (default 2 months). Records name the user from
`$ETB_USER` when set (useful in containers, where the image sets `USER=root`).

## STAC item check (`map2stac`)

`map2stac` builds the STAC item that `esgpublish` would send for a mapfile, without sending anything, and can
validate it against JSON schemas, to find what is wrong before publishing. It runs the publisher's own code
(esgcet): the same steps as `esgpublish` (mapfile, file scan, dataset records, PID, STAC conversion), up to the
point where `esgpublish` would send the item to the STAC Transaction API. No network, no login, nothing
registered: it works on an air-gapped cluster.

```bash
map2stac $DRS_SIMU --data-node esgf-node.ipsl.fr --data-root /data/drs=esg_dataroot -o $RUN/stac  # <variant>/.mapfiles
map2stac my.map --config esg.yaml -o stac/                 # an esgpublish configuration file instead
map2stac $DRS_SIMU ... -o $RUN/stac --esgvoc-schema                     # and validate each item (esgvoc's schema)
map2stac $DRS_SIMU ... -o $RUN/stac --schema cmip7-schema.json           # or against schema files
```

```text
VALID      MIP-DRS7.CMIP7.CMIP.CNRM-CERFACS.CNRM-ESM2-1e.piControl.r1i1p1f1.glb.day.ta.tavg-p19-hxy-air.g101.v20261214.map -> stac/MIP-DRS7.CMIP7....v20261214.json
INVALID    CMIP6.DCPP.NCAR.CESM1-1-CAM5-CMIP5.dcppA-hindcast.r10i1p1f1.Amon.psl.gn.v20261214.map -> stac/CMIP6.DCPP....v20261214.json
  note: cmip7_v2.5.11.json is https://esgf.github.io/stac-transaction-api/cmip7/v2.5.11/schema.json, the item declares https://esgf.github.io/stac-transaction-api/cmip6/v2.1.2/schema.json, ...
  cmip7_v2.5.11.json: <item>: 'summaries' is a required property
2 mapfile(s): 2 item(s) built, 0 not built; 1 valid, 1 invalid
```

- **Input**: mapfiles, or directories of `*.map` files (a directory also means its `.mapfiles/` folder: a variant
  folder of the DRS, where step 8 puts them), as `esgmapfile` writes them, **with checksums** (the item
  carries each file's SHA256: a mapfile made with `--no-checksum` is not built). The files the mapfile lists are
  read (time range, bounding box, variable), so they must be reachable from the container.
- **Configuration**: `--data-node` (the host in every asset `href`) and `--data-root PATH=NAME` (files under
  PATH are served as `https://<data node>/thredds/fileServer/NAME/...`) are enough. `--config` takes an
  `esgpublish` configuration file instead; the options override what it says. `--stac-api URL` starts the
  item's links (`self`, `parent`, ...), `--project` is for a mapfile whose name does not start with the project.
  The publisher's compliance checks are off (QA is its own step in the toolbox); `--qaqc` turns them on.
- **Output**: one `<dataset id>.json` per dataset in `-o DIR` (default: the current directory), written even when
  not valid, so it can be looked at, and `map2stac.json`: what was found, per mapfile (status and errors), and the
  counts; `etb todo` reads it (step 9, pre-test publication).
- **Validation**: `--esgvoc-schema` validates each item against the schema esgvoc generates for its project (the
  same as `esgvoc schema <project>`), from the image's vocabularies, the ones the item's declared extension version
  comes from: nothing to download. `--schema FILE` validates each item against that schema, offline; give it several times
  (the project's STAC extension schema, the [STAC item schema](https://schemas.stacspec.org/v1.1.0/item-spec/json-schema/item.json)...).
  A `$ref` to another schema is never downloaded: it is resolved from the files given, by their `$id` or by their
  file name next to the referring schema; `--ref FILE` gives a schema that is only referred to (the STAC item
  schema refers to `common.json`, `bands.json`… next to it, and to the GeoJSON `Feature.json` and
  `Geometry.json`). A schema that is not the extension the item declares (`stac_extensions`), often another version
  of it, gets a `note:`. The extension version the item declares comes from the image's esgvoc vocabularies.
- **Exit code**: 0 every item built (and valid), 1 an item is not valid, 3 an item could not be built (the
  publisher's messages say why), 2 a usage error.

## Quick start

```bash
# Build the image
make build

# Check the manifest and etb, run the test pipeline (QA/QC + esgdrs + esgmapfile), then the operator workflow
make test

# Unit tests of the toolbox scripts, on the host (no image needed; also run by CI on every PR).
# map2stac's run the publisher on mapfiles of the golden files: uvx installs esgcet for them.
make unit

# Interactive shell with your data mounted at /data
make run DATA=/path/to/netcdf/files

# Inside the container:
compliance-checker -t wcrp_cmip7 /data/*.nc
esgdrs make list -p cmip7 /data/
esgdrs make upgrade -p cmip7 --root /output /data/
esgmapfile make -p cmip7 --directory /output/MIP-DRS7/ --outdir /output/mapfiles
map2stac /output/mapfiles --data-node esgf.example.org --data-root /output=esg_dataroot -o /output/stac
```

## Workflow

The typical pre-publication pipeline is:

```
incoming netCDF files
    |
    v
1. QA/QC (compliance-checker)     -- validate against project standards
    |
    v
2. Repack (cmip7repack -z 2)      -- CMIP7 only: rechunk + compress (zlib level 2; cmip7repack default: 4)
    |
    v
3. DRS tree (esgdrs)              -- organize into standard directory structure
    |
    v
4. Mapfiles (esgmapfile)          -- generate publication mapfiles
    |
    v
5. STAC items (map2stac)          -- pre-test publication: build and validate what esgpublish will send, offline
    |
    v
ready for ESGF publication
```

Supported projects: **CMIP7**, **CMIP6**, **CORDEX-CMIP6**.

## Export for cluster deployment

```bash
# Export the image as a compressed tar archive
make save                   # produces esgf-toolbox.tar.gz
make save VARIANT=slim      # produces esgf-toolbox-slim.tar.gz
```

`make save` also writes the build's manifest and lockfile next to the archive (`esgf-toolbox.versions.json`,
`esgf-toolbox.uv.lock`). Keep them with any image you deploy: they record exactly what the image contains, and the
lockfile is what a future build would need to reproduce it.

Then transfer to your cluster and import using your container runtime:

```bash
# Singularity / Apptainer
singularity build esgf-toolbox.sif docker-archive:esgf-toolbox.tar.gz

# pcocc-rs
pcocc-rs image import docker-archive:esgf-toolbox.tar.gz esgf-toolbox

# Podman
podman load -i esgf-toolbox.tar.gz
```

### Running on TGCC (pcocc-rs)

Put these two functions in `~/.bashrc` (`IMG` = the name given to `pcocc-rs image import`). `tb` runs a command in the
image **and records it in the shared run log**; `tb0` runs it without recording, for help pages and quick looks.
`etb` subcommands (`todo`, `done`, `copy`, `log`, `versions`) are never wrapped: they write their own records.

```bash
IMG=esgf-toolbox-20261113
ETB_SHARED_LOG=/ccc/work/cont003/cmip7/cmip7/work/etb-runs.jsonl

tb0() {
    pcocc-rs run --env PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin \
        --env ETB_LOG="$ETB_SHARED_LOG" --env ETB_USER="$USER" "$IMG" -- "$@"
}
tb() {
    if [ "$1" = etb ]; then tb0 "$@"; else tb0 etb run -- "$@"; fi
}
```

```bash
tb esgqa -t wcrp_cmip7:1.0 -t cf:1.11 -o $RUN/qa_1 $WORK     # recorded
tb0 esgf-fix-tool apply --help                              # not recorded
tb etb todo                                                 # where each simulation stands
```

`etb todo` reads the steps from what `tb` recorded, and warns when a milestone has no matching command in the log, e.g. `linked` with no successful
`esgdrs make upgrade --link` on that simulation: a command run outside `tb` (or `etb run`) leaves a gap there.

## Test files

### Golden files

The `tests/golden/` directory contains small synthetic netCDF files (one per project, ~40-55 KB each) subsetted from real data. They are used by `make test` to validate the full pipeline inside the container (`tests/run_pipeline.sh`: QA/QC, esgdrs, esgmapfile, then `map2stac` on each mapfile).

To regenerate them from real source files in `test_data/`:

```bash
docker run --rm \
  -v $(pwd)/test_data:/test_data \
  -v $(pwd)/tests:/tests \
  esgf-toolbox python /tests/generate_golden.py
```

### Workflow test

`tests/run_workflow.sh` (part of `make test`) runs the whole operator workflow on a copy of the CMIP7 golden file,
offline, every step through `etb` as an operator would, and checks each one:

| Step | Checked |
|---|---|
| `etb copy`, twice | identical copy; the second run says it was already copied and copies nothing |
| `deduplicate --dry-run` | nothing to delete in the golden file |
| QA → `plan` → `apply` → QA | every finding with an implemented fix is gone, no new finding; the fixlog has the tool version, rules digest and the `etb_run_id` of the `apply` run |
| `cmip7repack -o` | files repacked in place, no `*_cmip7repack` copy |
| `esgdrs make upgrade --link` | `v<VERSION>/` symlinks to `files/d<VERSION>/`, `latest` → `v<VERSION>`, the DRS file **is** the WORK file (2 links) |
| `esgmapfile` | one mapfile for the version |
| `etb todo`, then `map2stac --esgvoc-schema`, with no network | after the mapfiles, the pre-test publication is next, with its command; the STAC item is valid against the schema esgvoc generates, named after the dataset, its asset the DRS file served by the data node, with the mapfile's checksum; then `etb todo`: 1 valid, publication next |
| `etb todo` along the way | a dry run does not count; the QA step shows the `classify` decision; `etb copy` is recorded as a run, its heartbeat removed |
| `etb done` …, `etb todo` | published, source removable 2 months later |
| `etb reopen`, new version | steps 3-10 to do again, copy kept; after `rm`, `src-removed` stays done |
| `etb abandon SIM02 --delete` | its WORK removed, hidden from `etb todo`, shown as abandoned by `--all`, the source untouched |
| new version | `apply` refuses the hard-linked file; with `--break-hardlinks`, WORK gets the fix and the published DRS file is unchanged |

The golden file has findings esgf-fix-tool can fix (e.g. `history` on the data variable) and some it cannot
(repacking, review rules), so the QA decision stays `new_rule`; the test checks that what can be fixed is fixed.

### Broken variants

The `tests/broken/` directory contains intentionally broken netCDF files to test failure paths and understand how the tools behave with bad input. Generate them with:

```bash
uvx --from netCDF4 python tests/generate_broken.py
```

Key finding: **esgdrs cross-references the filename and global attributes**. When one is wrong, it falls back to the other. QA/QC (compliance-checker) is the real gatekeeper — it catches issues in all cases.

| Category | QA/QC | esgdrs | Example |
|---|---|---|---|
| Wrong attribute only | Catches it | **Succeeds** (uses filename) | `source_id` attr set to `FAKE-MODEL-999`, filename unchanged |
| Wrong filename only | Catches it | **Succeeds** (uses attributes) | File renamed with wrong `source_id`, attribute unchanged |
| Both wrong | Catches it | **Fails** (SKIPPED) | Both filename and attribute have wrong `source_id` |
| Corrupted file | Crashes | **Fails** (InvalidNetCDF) | Truncated file, non-netCDF file |

## Known limitations

- **CORDEX compliance-checker requires network access**: the `wcrp_cordex_cmip6` checker downloads CMOR tables from GitHub at runtime via `pooch`. This will not work on air-gapped clusters. The esgdrs and esgmapfile steps work fully offline.
- **map2stac needs checksummed mapfiles**: `esgmapfile --no-checksum` saves time, but the STAC item carries each
  file's SHA256, so such a mapfile is not built.
- **map2stac --schema takes files**: other schemas than esgvoc's (the STAC item schema...) are not in the image;
  download them where there is network, and bring them along.
- **Vocabulary updates**: to get the latest controlled vocabularies, rebuild the image (`make build`). The esgvoc snapshots are baked into the image at build time; `esgf-toolbox-versions` shows which ones.
