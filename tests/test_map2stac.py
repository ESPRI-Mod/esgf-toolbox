"""Unit tests for toolbox/map2stac.py, run on the host with the publisher installed: make unit.

The mapfiles are made here from the golden files, as esgmapfile writes them (a DRS tree, one line per file
with its SHA256), so the whole publisher runs: file scan, dataset records, PID, STAC conversion.
"""

import hashlib
import json
import shutil
import socket
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "toolbox"))
import map2stac  # noqa: E402

runner = CliRunner()
VERSION = "20261214"
DATA_NODE = "esgf.example.org"
DATASETS = {
    "CMIP7": "MIP-DRS7.CMIP7.CMIP.CNRM-CERFACS.CNRM-ESM2-1e.piControl.r1i1p1f1.glb.day.ta.tavg-p19-hxy-air.g101",
    "CMIP6": "CMIP6.DCPP.NCAR.CESM1-1-CAM5-CMIP5.dcppA-hindcast.r10i1p1f1.Amon.psl.gn",
    "CORDEX-CMIP6": "CORDEX-CMIP6.DD.EUR-12.GERICS.ERA5.evaluation.r1i1p1f1.REMO2020-2-2.v1-r1.mon.tas",
}


@pytest.fixture(autouse=True)
def schema_version(monkeypatch):
    """The extension version comes from the esgvoc databases, which are in the image, not on the host."""
    from esgvoc.apps.jsg import json_schema_generator as jsg
    monkeypatch.setattr(jsg, "get_schema_version", lambda namespace: "v9.9.9", raising=False)


def make_mapfile(tmp_path: Path, project: str, *, checksum: bool = True) -> Path:
    """DRS tree under tmp_path/drs and its mapfile in tmp_path/mapfiles, as esgdrs + esgmapfile make them."""
    dataset = DATASETS[project]
    golden = next((TESTS / "golden" / project).glob("*.nc"))
    vdir = tmp_path / "drs" / dataset.replace(".", "/") / f"v{VERSION}"
    vdir.mkdir(parents=True)
    nc = vdir / golden.name
    shutil.copy(golden, nc)
    fields = [f"{dataset}.v{VERSION}", str(nc), str(nc.stat().st_size), f"mod_time={nc.stat().st_mtime}"]
    if checksum:
        fields += [f"checksum={hashlib.sha256(nc.read_bytes()).hexdigest()}", "checksum_type=SHA256"]
    mapfile = tmp_path / "mapfiles" / f"{dataset}.v{VERSION}.map"
    mapfile.parent.mkdir(exist_ok=True)
    mapfile.write_text(" | ".join(fields) + "\n")
    return mapfile


def invoke(tmp_path, *args):
    common = ["--data-node", DATA_NODE, "--data-root", f"{tmp_path / 'drs'}=esg_dataroot",
              "-o", str(tmp_path / "items")]
    return runner.invoke(map2stac.app, [*map(str, args), *common])


def item_of(tmp_path, project):
    return json.loads((tmp_path / "items" / f"{DATASETS[project]}.v{VERSION}.json").read_text())


def write_schema(tmp_path, name, schema):
    path = tmp_path / name
    path.write_text(json.dumps(schema))
    return path


# --- the item, built by the publisher's own code ---

@pytest.mark.parametrize("project, collection, namespace", [
    ("CMIP7", "CMIP7", "cmip7"), ("CMIP6", "CMIP6", "cmip6"), ("CORDEX-CMIP6", "CORDEX-CMIP6", "cordex-cmip6")])
def test_builds_the_item_esgpublish_would_send(tmp_path, project, collection, namespace):
    mapfile = make_mapfile(tmp_path, project)
    result = invoke(tmp_path, mapfile)
    assert result.exit_code == 0, result.output
    assert "BUILT" in result.output and "1 item(s) built, 0 not built" in result.output
    item = item_of(tmp_path, project)
    assert item["type"] == "Feature" and item["id"] == f"{DATASETS[project]}.v{VERSION}"
    assert item["collection"] == collection
    assert f"https://esgf.github.io/stac-transaction-api/{namespace}/v9.9.9/schema.json" in item["stac_extensions"]
    assert item["properties"]["version"] == VERSION
    assert any(key.startswith(f"{namespace}:") for key in item["properties"])
    (name, asset), = item["assets"].items()
    nc = next((tmp_path / "drs").rglob("*.nc"))
    assert name == nc.name
    assert asset["href"] == (f"https://{DATA_NODE}/thredds/fileServer/esg_dataroot/"
                             f"{nc.relative_to(tmp_path / 'drs')}")
    assert asset["alternate:name"] == DATA_NODE
    assert asset["file:checksum"] == "1220" + hashlib.sha256(nc.read_bytes()).hexdigest()
    assert asset["file:size"] == nc.stat().st_size


def test_needs_no_network(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError(f"network access: {args}")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"))
    assert result.exit_code == 0, result.output


def test_a_directory_means_its_mapfiles(tmp_path):
    for project in DATASETS:
        make_mapfile(tmp_path, project)
    (tmp_path / "mapfiles" / "README.txt").write_text("not a mapfile")
    result = invoke(tmp_path, tmp_path / "mapfiles")
    assert result.exit_code == 0, result.output
    assert "3 mapfile(s): 3 item(s) built" in result.output
    assert sorted(p.name for p in (tmp_path / "items").iterdir()) == sorted(
        [f"{dataset}.v{VERSION}.json" for dataset in DATASETS.values()] + [map2stac.SUMMARY])


def test_a_variant_folder_means_its_mapfiles_folder(tmp_path):
    """Step 8 puts the mapfiles in <variant>/.mapfiles of the DRS: map2stac $DRS_SIMU finds them."""
    mapfile = make_mapfile(tmp_path, "CMIP7")
    variant = tmp_path / "drs" / "MIP-DRS7" / "CMIP7" / "CMIP" / "CNRM-CERFACS" / "CNRM-ESM2-1e" / "piControl" / "r1i1p1f1"
    (variant / ".mapfiles").mkdir()
    mapfile.rename(variant / ".mapfiles" / mapfile.name)
    result = invoke(tmp_path, variant)
    assert result.exit_code == 0, result.output
    assert "1 mapfile(s): 1 item(s) built" in result.output


def test_stac_api_starts_the_links(tmp_path):
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--stac-api", "https://stac.example.org")
    assert result.exit_code == 0, result.output
    links = {link["rel"]: link["href"] for link in item_of(tmp_path, "CMIP7")["links"]}
    assert links["self"] == f"https://stac.example.org/collections/CMIP7/items/{DATASETS['CMIP7']}.v{VERSION}"


def test_restores_the_publisher_and_argv(tmp_path):
    from esgcet.project.generic_pub import BasePublisher
    before = BasePublisher.index_pub, BasePublisher.update, list(sys.argv)
    invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"))
    assert (BasePublisher.index_pub, BasePublisher.update, sys.argv) == before


# --- items that cannot be built: exit 3 ---

def test_a_mapfile_without_checksums_is_not_built(tmp_path):
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7", checksum=False))
    assert result.exit_code == map2stac.EXIT_NOT_BUILT, result.output
    assert "NOT BUILT" in result.output and "0 item(s) built, 1 not built" in result.output


def test_a_file_outside_the_data_roots_is_not_built(tmp_path):
    mapfile = make_mapfile(tmp_path, "CMIP7")
    result = runner.invoke(map2stac.app, [str(mapfile), "--data-node", DATA_NODE,
                                          "--data-root", "/elsewhere=esg_dataroot", "-o", str(tmp_path / "items")])
    assert result.exit_code == map2stac.EXIT_NOT_BUILT, result.output
    assert "NOT BUILT" in result.output and "does not match any data roots" in result.output
    assert [p.name for p in (tmp_path / "items").iterdir()] == [map2stac.SUMMARY]  # no item


def test_one_failure_does_not_stop_the_others(tmp_path):
    make_mapfile(tmp_path / "a", "CMIP6", checksum=False)
    make_mapfile(tmp_path / "b", "CMIP7")
    result = invoke(tmp_path, *(tmp_path / x / "mapfiles" for x in "ab"),
                    "--data-root", f"{tmp_path}=root")
    assert result.exit_code == map2stac.EXIT_NOT_BUILT, result.output
    assert "2 mapfile(s): 1 item(s) built, 1 not built" in result.output


# --- validation: exit 1 when an item is not valid ---

def test_valid_item(tmp_path):
    schema = write_schema(tmp_path, "s.json", {
        "type": "object", "required": ["id", "properties"],
        "properties": {"properties": {"type": "object", "required": ["cmip7:variable_id"]}}})
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--schema", schema)
    assert result.exit_code == 0, result.output
    assert "VALID" in result.output and "1 valid, 0 invalid" in result.output


def test_invalid_item_says_where_and_why(tmp_path):
    schema = write_schema(tmp_path, "s.json", {
        "type": "object",
        "properties": {"properties": {"type": "object", "required": ["cmip7:not_a_field"]}}})
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--schema", schema)
    assert result.exit_code == map2stac.EXIT_INVALID, result.output
    assert "INVALID" in result.output
    assert "s.json: properties: 'cmip7:not_a_field' is a required property" in result.output
    assert (tmp_path / "items" / f"{DATASETS['CMIP7']}.v{VERSION}.json").is_file()  # written anyway, to look at


def test_validates_against_each_schema(tmp_path):
    ok = write_schema(tmp_path, "ok.json", {"type": "object"})
    bad = write_schema(tmp_path, "bad.json", {"type": "object", "required": ["nope"]})
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--schema", ok, "--schema", bad)
    assert result.exit_code == map2stac.EXIT_INVALID
    assert "bad.json: <item>: 'nope' is a required property" in result.output
    assert "ok.json:" not in result.output


# --- --esgvoc-schema: the schema esgvoc generates for each item's project; the summary for etb todo ---

@pytest.fixture
def esgvoc(monkeypatch):
    """esgvoc's schema generator (its databases are in the image, not on the host): CMIP7 requires a variable_id,
    any other project is unknown. The projects asked for are recorded."""
    from esgvoc.apps.jsg import json_schema_generator as jsg
    asked = []

    def generate(project):
        asked.append(project)
        if project != "cmip7":
            raise ValueError(f"{project} is not installed")
        return {"$id": "https://esgf.github.io/stac-transaction-api/cmip7/v9.9.9/schema.json#", "type": "object",
                "properties": {"properties": {"required": ["cmip7:variable_id"]}}}
    monkeypatch.setattr(jsg, "generate_json_schema", generate)
    return asked


def summary_of(tmp_path):
    return json.loads((tmp_path / "items" / map2stac.SUMMARY).read_text())


def test_esgvoc_schema_of_the_items_project(tmp_path, esgvoc):
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--esgvoc-schema")
    assert result.exit_code == 0, result.output
    assert "VALID" in result.output and "note:" not in result.output  # the version the item declares
    assert esgvoc == ["cmip7"]
    summary = summary_of(tmp_path)
    assert summary["validated"] and summary["schemas"] == ["esgvoc"] and summary["exit_code"] == 0
    assert (summary["mapfiles"], summary["built"], summary["valid"], summary["invalid"], summary["not_built"]) == (
        1, 1, 1, 0, 0)
    (row,) = summary["results"]
    assert row == {"mapfile": str(tmp_path / "mapfiles" / f"{DATASETS['CMIP7']}.v{VERSION}.map"),
                   "item": f"{DATASETS['CMIP7']}.v{VERSION}", "status": "valid", "errors": []}


def test_esgvoc_schema_generated_once_per_project(tmp_path, esgvoc):
    for project in ("CMIP7", "CMIP6"):
        make_mapfile(tmp_path, project)
    shutil.copy(next((tmp_path / "mapfiles").glob("MIP-DRS7*.map")), tmp_path / "mapfiles" / "MIP-DRS7.copy.map")
    result = invoke(tmp_path, tmp_path / "mapfiles", "--esgvoc-schema")
    assert sorted(esgvoc) == ["cmip6", "cmip7"]
    assert result.exit_code == map2stac.EXIT_INVALID, result.output
    assert "esgvoc cmip6: no schema: ValueError: cmip6 is not installed" in result.output
    assert summary_of(tmp_path)["valid"] == 2 and summary_of(tmp_path)["invalid"] == 1


def test_esgvoc_schema_finds_what_is_wrong(tmp_path, esgvoc, monkeypatch):
    from esgvoc.apps.jsg import json_schema_generator as jsg
    monkeypatch.setattr(jsg, "generate_json_schema", lambda project: {
        "type": "object", "properties": {"properties": {"required": ["cmip7:not_a_field"]}}})
    result = invoke(tmp_path, make_mapfile(tmp_path, "CMIP7"), "--esgvoc-schema")
    assert result.exit_code == map2stac.EXIT_INVALID
    (row,) = summary_of(tmp_path)["results"]
    assert row["status"] == "invalid" and row["errors"] == [
        "esgvoc cmip7: properties: 'cmip7:not_a_field' is a required property"]


def test_summary_without_validation_and_for_items_not_built(tmp_path):
    make_mapfile(tmp_path, "CMIP7")
    bad = make_mapfile(tmp_path / "b", "CMIP6", checksum=False)
    result = invoke(tmp_path, tmp_path / "mapfiles", bad, "--data-root", f"{tmp_path}=root")
    assert result.exit_code == map2stac.EXIT_NOT_BUILT
    summary = summary_of(tmp_path)
    assert not summary["validated"] and summary["schemas"] == [] and summary["exit_code"] == 3
    assert [r["status"] for r in summary["results"]] == ["built", "not built"]
    assert summary["results"][1]["item"] is None and summary["results"][1]["errors"]


def test_the_summary_is_written_as_it_goes(tmp_path, monkeypatch):
    """etb todo shows map2stac's progress from its summary: rewritten after each mapfile, final at the end."""
    for project in ("CMIP7", "CMIP6"):
        make_mapfile(tmp_path, project)
    seen = []
    build = map2stac.build_items

    def watching(mapfile, *args):
        seen.append(json.loads((tmp_path / "items" / map2stac.SUMMARY).read_text()))
        return build(mapfile, *args)
    monkeypatch.setattr(map2stac, "build_items", watching)
    assert invoke(tmp_path, tmp_path / "mapfiles").exit_code == 0
    assert [(s["done"], s["mapfiles"], s["finished"], s["exit_code"]) for s in seen] == [(0, 2, False, None),
                                                                                       (1, 2, False, None)]
    assert seen[1]["results"][0]["status"] == "built"
    final = summary_of(tmp_path)
    assert (final["done"], final["finished"], final["exit_code"]) == (2, True, 0)
    assert final["started"] <= final["time"]


# --- validate(): $refs resolved offline, readable messages ---

ITEM = {"id": "x", "type": "Feature", "stac_extensions": ["https://example.org/ext/v1.0.0/schema.json"],
        "properties": {"size": 3}}


def test_ref_by_id_resolves_from_ref_files(tmp_path):
    main = (tmp_path / "main.json", {"$ref": "https://example.org/size.json"})
    size = (tmp_path / "size.json", {"$id": "https://example.org/size.json",
                                      "properties": {"properties": {"properties": {"size": {"type": "string"}}}}})
    assert map2stac.validate(ITEM, [main], [size]) == ["main.json: properties/size: 3 is not of type 'string'"]


def test_relative_ref_resolves_by_file_name(tmp_path):
    """The STAC item schema refers to "common.json" etc. next to it, whose own $id may differ (upstream typo)."""
    main = (tmp_path / "item.json", {"$id": "https://example.org/spec/item.json", "$ref": "common.json"})
    common = (tmp_path / "common.json", {"$id": "https://example.org/spec/commonjson", "required": ["nope"]})
    assert map2stac.validate(ITEM, [main], [common]) == ["item.json: <item>: 'nope' is a required property"]


def test_unresolvable_ref_is_reported_not_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("network access"))
    main = (tmp_path / "main.json", {"$ref": "https://geojson.org/schema/Feature.json"})
    (error,) = map2stac.validate(ITEM, [main], [])
    assert error.startswith("main.json: cannot validate:") and "Feature.json" in error and "--ref" in error


def test_anyof_gives_the_best_branch_not_the_whole_item(tmp_path):
    schema = (tmp_path / "s.json", {"anyOf": [{"required": ["nope"]},
                                               {"properties": {"properties": {"required": ["neither"]}}}]})
    (error,) = map2stac.validate(ITEM, [schema], [])
    assert "required property" in error and "'stac_extensions'" not in error


def test_note_when_the_schema_is_not_the_declared_extension(tmp_path):
    declared = (tmp_path / "a.json", {"$id": "https://example.org/ext/v1.0.0/schema.json#"})
    other = (tmp_path / "b.json", {"$id": "https://example.org/ext/v2.0.0/schema.json#"})
    core = (tmp_path / "c.json", {"$id": "https://schemas.stacspec.org/v1.1.0/item-spec/json-schema/item.json"})
    notes = map2stac.extension_notes(ITEM, [declared, other, core])
    assert len(notes) == 1 and notes[0].startswith("b.json is https://example.org/ext/v2.0.0/schema.json,")


# --- options and configuration ---

def test_options_override_the_config_and_offline_defaults(tmp_path):
    config = tmp_path / "esg.yaml"
    config.write_text("data_node: old.example.org\ndata_roots:\n  /old: old\ndisable_qaqc: false\n"
                      "pid_creds:\n  host:\n    port: 5671\n")
    cfg = map2stac.publisher_config(config, "new.example.org", ["/data/drs/=root"], "https://stac", qaqc=False)
    assert cfg["data_node"] == "new.example.org" and cfg["data_roots"] == {"/data/drs": "root"}
    assert cfg["stac_config"]["stac_api"] == "https://stac"
    assert cfg["disable_qaqc"] is True and cfg["pid_creds"] == {"host": {"port": 5671}}
    assert cfg["cmor_path"]


def test_config_alone_is_enough(tmp_path):
    config = tmp_path / "esg.yaml"
    config.write_text("data_node: node\ndata_roots:\n  /data: root\n")
    cfg = map2stac.publisher_config(config, None, [], None, qaqc=True)
    assert cfg["data_node"] == "node" and cfg["data_roots"] == {"/data": "root"} and cfg["disable_qaqc"] is False


@pytest.mark.parametrize("node, roots, wrong", [
    (None, ["/d=r"], "--data-node"), ("n", [], "--data-root"), ("n", ["/d"], "--data-root"),
    ("n", ["=r"], "--data-root")])
def test_missing_or_malformed_options(node, roots, wrong):
    with pytest.raises(typer.BadParameter) as exc:
        map2stac.publisher_config(None, node, roots, None, qaqc=False)
    assert exc.value.param_hint == wrong


def test_usage_errors_exit_2(tmp_path):
    assert runner.invoke(map2stac.app, [str(tmp_path / "missing.map"), "--data-node", "n",
                                        "--data-root", "/d=r"]).exit_code == 2
    assert runner.invoke(map2stac.app, [str(tmp_path), "--data-node", "n", "--data-root", "/d=r"]).exit_code == 2
    mapfile = make_mapfile(tmp_path, "CMIP7")
    assert runner.invoke(map2stac.app, [str(mapfile), "--data-node", "n"]).exit_code == 2
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert invoke(tmp_path, mapfile, "--schema", bad).exit_code == 2
