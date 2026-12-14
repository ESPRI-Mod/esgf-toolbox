#!/app/.venv/bin/python
"""map2stac: the STAC item esgpublish would send for a mapfile, built offline, optionally validated.

\b
    map2stac MAPFILE... --data-node HOST --data-root PATH=NAME [-o DIR] [--esgvoc-schema]
    map2stac MAPFILE... --config esg.yaml [--schema FILE]... [--ref FILE]...

It runs the publisher's own code (esgcet, the esg-publisher package): the same steps as esgpublish
(mapfile, file scan, dataset records, PID, STAC conversion), and stops where esgpublish would send the
item to the STAC Transaction API. Nothing is sent, nothing is registered, no login is needed. Each item
is written to DIR/<dataset id>.json, and what was found to DIR/map2stac.json.

A directory as MAPFILE means every *.map file in it, and in its .mapfiles/ folder (a variant folder of the
DRS, where the toolbox puts them: map2stac $DRS_SIMU). --config takes an esgpublish configuration file;
--data-node, --data-root and --stac-api override what it says. The publisher's QA (compliance checker)
is off unless --qaqc: in the toolbox, QA is its own step.

--esgvoc-schema validates each item against the JSON schema esgvoc generates for its project (as
`esgvoc schema <project>` does), from the vocabularies installed here: the extension version the item
declares comes from the same vocabularies. --schema validates each item against a JSON schema file (the project's STAC extension schema, the STAC
item schema...), offline; give it several times to validate against each. A $ref to another schema is
resolved from the --schema and --ref files, by their $id, never downloaded: --ref is for a schema that
is only $ref'ed (e.g. the GeoJSON schemas of the STAC item schema).

Exit code: 0 every item built (and valid), 1 an item is not valid, 3 an item could not be built,
2 a usage error.
"""

from __future__ import annotations

import json
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
import yaml

app = typer.Typer(help=__doc__, add_completion=False, rich_markup_mode=None)

EXIT_INVALID = 1
EXIT_NOT_BUILT = 3
MAX_ERRORS = 20
SUMMARY = "map2stac.json"  # in the output directory: what was found, for etb todo


def _mapfiles(paths: list[Path]) -> list[Path]:
    found = []
    for path in paths:
        if path.is_dir():  # its mapfiles, and those of its .mapfiles/ (a variant folder of the DRS)
            found += sorted(p for p in [*path.glob("*.map"), *path.glob(".mapfiles/*.map")] if p.is_file())
        elif path.is_file():
            found.append(path)
        else:
            raise typer.BadParameter(f"{path}: no such file or directory", param_hint="MAPFILE")
    return found


def publisher_config(config: Path | None, data_node: str | None, data_roots: list[str],
                     stac_api: str | None, qaqc: bool) -> dict:
    """The esgpublish configuration map2stac runs with: CONFIG, the options over it, offline defaults."""
    cfg = (yaml.safe_load(config.read_text()) or {}) if config else {}
    if data_node:
        cfg["data_node"] = data_node
    if data_roots:
        roots = {}
        for item in data_roots:
            path, sep, name = item.partition("=")
            if not sep or not path or not name:
                raise typer.BadParameter(f"{item!r}: expected PATH=NAME", param_hint="--data-root")
            roots[path.rstrip("/") or "/"] = name
        cfg["data_roots"] = roots
    if stac_api:
        cfg.setdefault("stac_config", {})["stac_api"] = stac_api
    if not cfg.get("data_node"):
        raise typer.BadParameter("required (or data_node in --config)", param_hint="--data-node")
    if not cfg.get("data_roots") or cfg["data_roots"] == "none":
        raise typer.BadParameter("required, e.g. --data-root /data/drs=esg_dataroot (or data_roots in --config)",
                                 param_hint="--data-root")
    cfg["disable_qaqc"] = not qaqc
    # Read by esgpublish's argument parsing only, never used to build the item.
    cfg.setdefault("cmor_path", "/unused")
    cfg.setdefault("pid_creds", {})
    return cfg


@contextmanager
def offline_publisher(items: list[dict]):
    """esgpublish's workflow up to the STAC item: index_pub keeps the item instead of sending it, update
    (which asks the STAC API for earlier versions) does nothing. Every project publisher but CREATE-IP
    inherits both from BasePublisher."""
    from esgcet.project.generic_pub import BasePublisher
    from esgcet.stac.stac_converter import ESGSTACConverter

    def index_pub(self, dataset_records):
        item = ESGSTACConverter(self.argdict.get("stac_config", {})).convert2stac(dataset_records)
        if item is not None:
            items.append(item)
        return item is not None

    saved = BasePublisher.index_pub, BasePublisher.update
    BasePublisher.index_pub, BasePublisher.update = index_pub, lambda self, json_data: None
    try:
        yield
    finally:
        BasePublisher.index_pub, BasePublisher.update = saved


def build_items(mapfile: Path, config_file: Path, project: str | None, verbose: bool) -> list[dict]:
    """Run esgpublish's own code on one mapfile, as `esgpublish --map MAPFILE --config CONFIG_FILE` would."""
    from esgcet.pub_internal import PubRunner, publog
    from esgcet.util.args import PublisherArgs

    # PublisherArgs reads esgpublish's options from sys.argv: give it those, then put ours back.
    argv = ["esgpublish", "--map", str(mapfile), "--config", str(config_file),
            "--verbose" if verbose else "--silent"] + (["--project", project] if project else [])
    items: list[dict] = []
    saved_argv, sys.argv = sys.argv, argv
    try:
        with offline_publisher(items):
            PubRunner(publog).run(str(mapfile), PublisherArgs())
    finally:
        sys.argv = saved_argv
    return items


def load_schemas(paths: list[Path], option: str) -> list[tuple[Path, dict]]:
    schemas = []
    for path in paths:
        try:
            schemas.append((path, json.loads(path.read_text())))
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(f"{path}: {exc}", param_hint=option) from None
    return schemas


def _id(schema: dict) -> str | None:
    return schema["$id"].rstrip("#") if "$id" in schema else None


def _registry(schemas: list[tuple[Path, dict]]):
    """Every schema by its $id, and by its file name next to every $id (a relative $ref such as "common.json"
    in the STAC item schema), so that $refs resolve offline. A $ref to anything else fails: it is reported,
    never fetched."""
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012, specification_with

    bases = {_id(schema).rsplit("/", 1)[0] for _, schema in schemas if _id(schema) and "/" in _id(schema)}
    resources = {}
    for path, schema in schemas:
        resource = Resource.from_contents(
            schema, default_specification=specification_with(schema.get("$schema", ""), default=DRAFT202012))
        for uri in {f"{base}/{path.name}" for base in bases} | ({_id(schema)} if _id(schema) else set()):
            resources.setdefault(uri, resource)
    return Registry().with_resources(resources.items())


def _message(error, limit: int = 300) -> str:
    """The most specific reason: for anyOf/oneOf, the best match among the branches, not the whole item."""
    from jsonschema.exceptions import best_match

    while error.context:
        error = best_match(error.context)
    where = "/".join(map(str, error.absolute_path)) or "<item>"
    message = error.message if len(error.message) <= limit else error.message[:limit] + " ..."
    return f"{where}: {message}"


def validate(item: dict, schemas: list[tuple[Path, dict]], refs: list[tuple[Path, dict]]) -> list[str]:
    """Errors of ITEM against each of SCHEMAS, as 'schema: path: message'. $refs resolve among SCHEMAS and REFS."""
    import jsonschema

    registry = _registry(schemas + refs)
    errors = []
    for path, schema in schemas:
        validator = jsonschema.validators.validator_for(schema)(schema, registry=registry)
        try:
            found = sorted(validator.iter_errors(item), key=lambda e: list(map(str, e.absolute_path)))
        except Exception as exc:  # an unresolvable $ref, a broken schema
            errors.append(f"{path.name}: cannot validate: {type(exc).__name__}: {exc} (--ref FILE to give it)")
            continue
        errors += [f"{path.name}: {_message(e)}" for e in found]
    return errors


def esgvoc_schemas(item: dict, cache: dict) -> list[tuple[Path, dict]] | str:
    """The schema esgvoc generates for the item's project (its collection, e.g. cmip7), or why there is none."""
    project = str(item.get("collection", "")).lower()
    if project not in cache:
        try:
            from esgvoc.apps.jsg.json_schema_generator import generate_json_schema
            cache[project] = (Path(f"esgvoc {project}"), generate_json_schema(project))
        except Exception as exc:  # not in the installed vocabularies, esgvoc too old...
            cache[project] = f"esgvoc {project}: no schema: {type(exc).__name__}: {exc}"
    found = cache[project]
    return found if isinstance(found, str) else [found]


def extension_notes(item: dict, schemas: list[tuple[Path, dict]]) -> list[str]:
    """A schema given that is not one the item declares: usually another version of the same extension."""
    declared = item.get("stac_extensions", [])
    return [f"{path.name} is {_id(schema)}, the item declares {', '.join(declared)}"
            for path, schema in schemas
            if _id(schema) and "schemas.stacspec.org" not in _id(schema) and _id(schema) not in declared]


@app.command(help=__doc__)
def main(
    mapfiles: Annotated[list[Path], typer.Argument(help="mapfiles, or directories of *.map files (or of a "
                                                         ".mapfiles/ folder of them)")],
    config: Annotated[Path | None, typer.Option("--config", "-c", exists=True, dir_okay=False,
                                                help="an esgpublish configuration file (esg.yaml)")] = None,
    data_node: Annotated[str | None, typer.Option(help="data node host name, in every asset href")] = None,
    data_root: Annotated[list[str] | None, typer.Option(
        help="PATH=NAME: files under PATH are served as https://<data node>/thredds/fileServer/NAME/...; "
             "may be repeated")] = None,
    stac_api: Annotated[str | None, typer.Option(help="STAC API URL, the start of the item's links")] = None,
    project: Annotated[str | None, typer.Option(help="project, when the mapfile name does not start with it")] = None,
    schema: Annotated[list[Path] | None, typer.Option(help="JSON schema to validate each item against; "
                                                           "may be repeated")] = None,
    ref: Annotated[list[Path] | None, typer.Option(help="JSON schema only $ref'ed by a --schema, by its $id "
                                                        "(not validated against); may be repeated")] = None,
    esgvoc_schema: Annotated[bool, typer.Option("--esgvoc-schema", help="validate each item against the schema "
                                                "esgvoc generates for its project")] = False,
    outdir: Annotated[Path, typer.Option("--outdir", "-o", help="where to write <dataset id>.json")] = Path("."),
    qaqc: Annotated[bool, typer.Option("--qaqc", help="run the publisher's compliance checks first")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="the publisher's debug log")] = False,
) -> None:
    files = _mapfiles(mapfiles)
    if not files:
        raise typer.BadParameter("no *.map file found", param_hint="MAPFILE")
    schemas = load_schemas(schema or [], "--schema")
    refs = load_schemas(ref or [], "--ref")
    cfg = publisher_config(config, data_node, data_root or [], stac_api, qaqc)
    outdir.mkdir(parents=True, exist_ok=True)

    validated = bool(schemas) or esgvoc_schema
    generated: dict = {}
    results: list[dict] = []
    started = datetime.now(UTC).isoformat(timespec="seconds")

    def write_summary(done: int, code: int | None = None) -> None:
        """What was found so far, rewritten after each mapfile (etb todo shows the progress), final with the exit code."""
        count = {k: sum(r["status"] == k for r in results) for k in ("valid", "invalid", "not built")}
        (outdir / SUMMARY).write_text(json.dumps({
            "started": started, "time": datetime.now(UTC).isoformat(timespec="seconds"), "finished": code is not None,
            "exit_code": code, "mapfiles": len(files), "done": done,
            "built": len(results) - count["not built"], "not_built": count["not built"], "validated": validated,
            "schemas": [p.name for p, _ in schemas] + (["esgvoc"] if esgvoc_schema else []),
            "valid": count["valid"], "invalid": count["invalid"], "results": results}, indent=1) + "\n")

    write_summary(0)
    with tempfile.TemporaryDirectory(prefix="map2stac-") as tmp:
        config_file = Path(tmp) / "esg.yaml"
        config_file.write_text(yaml.safe_dump(cfg))
        for done, mapfile in enumerate(files):
            if done:
                write_summary(done)
            try:
                items = build_items(mapfile, config_file, project, verbose)
                problem = None if items else "no item (see the publisher's messages above)"
            except KeyboardInterrupt:
                raise
            except SystemExit:  # the publisher exits on errors, after logging them
                items, problem = [], "the publisher stopped (see its messages above)"
            except BaseException as exc:  # the publisher raises bare BaseExceptions too (a path out of the data roots)
                items, problem = [], f"{type(exc).__name__}: {exc}"
            if problem:
                results.append({"mapfile": str(mapfile), "item": None, "status": "not built", "errors": [problem]})
                typer.echo(f"NOT BUILT  {mapfile.name}: {problem}")
                continue
            for item in items:
                out = outdir / f"{item['id']}.json"
                out.write_text(json.dumps(item, indent=2) + "\n")
                against = list(schemas)
                errors = []
                if esgvoc_schema:
                    found = esgvoc_schemas(item, generated)
                    if isinstance(found, str):
                        errors.append(found)
                    else:
                        against += found
                errors += validate(item, against, refs) if against else []
                status = "invalid" if errors else "valid" if validated else "built"
                results.append({"mapfile": str(mapfile), "item": item["id"], "status": status, "errors": errors})
                typer.echo(f"{status.upper():9}  {mapfile.name} -> {out}")
                for note in extension_notes(item, against):
                    typer.echo(f"  note: {note}")
                for error in errors[:MAX_ERRORS]:
                    typer.echo(f"  {error}")
                if len(errors) > MAX_ERRORS:
                    typer.echo(f"  ... {len(errors) - MAX_ERRORS} more")

    count = {status: sum(r["status"] == status for r in results) for status in ("valid", "invalid", "not built")}
    built = len(results) - count["not built"]
    summary = f"{len(files)} mapfile(s): {built} item(s) built, {count['not built']} not built"
    if validated:
        summary += f"; {count['valid']} valid, {count['invalid']} invalid"
    typer.echo(summary)
    code = EXIT_NOT_BUILT if count["not built"] else EXIT_INVALID if count["invalid"] else 0
    write_summary(len(files), code)
    raise typer.Exit(code)


if __name__ == "__main__":
    app()
