"""[library] folders / exclude_folders: which part of the root is the library."""

from __future__ import annotations

import os
import shutil
import sys
import threading

import audiogen as ag
import pytest
from conftest import OLD_MTIME
from test_browse import get_json
from test_sync import install_fakes

from foley import browse, config, scan, status, sync
from foley.catalog import db

# The characters folder names tend to have: &, +, ~, spaces, CJK.
ODD = ["extra/Rain & Wind90+", "extra/Tape 70~80", "extra/Hum+Buzz",
       "extra/\u96e8\u306e\u97f3 \u96c6"]
OTHER = "extra/not chosen"


def _add(library, rel, seed):
    ag.write(library / rel, ag.noise(0.05, seed=seed))
    os.utime(library / rel, (OLD_MTIME, OLD_MTIME))


@pytest.fixture
def calls(monkeypatch):
    return install_fakes(monkeypatch)


@pytest.fixture
def bank(cfg, library, calls):
    """The fixture library plus oddly named folders, those chosen."""
    for i, folder in enumerate(ODD):
        _add(library, f"{folder}/a{i}.wav", 100 + i)
    _add(library, f"{ODD[0]}/old/b.wav", 110)
    _add(library, f"{OTHER}/c.wav", 111)
    cfg.folders = list(ODD)
    return cfg


def _rows(cfg) -> dict[str, str]:
    conn = db.open_catalog(cfg)
    try:
        return dict(conn.execute("SELECT rel_path, status FROM assets").fetchall())
    finally:
        conn.close()


def _chosen_files(folders=ODD) -> list[str]:
    files = [f"{folder}/a{ODD.index(folder)}.wav" for folder in folders]
    if ODD[0] in folders:
        files.append(f"{ODD[0]}/old/b.wav")
    return sorted(files)


def _listed(monkeypatch) -> list[str]:
    seen: list[str] = []
    real = os.scandir

    def scandir(path="."):
        seen.append(os.path.normcase(os.fspath(path)))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return seen


# --------------------------------------------------------------------------- config


def test_config_reads_and_normalizes_folders(tmp_path):
    cfg = config.from_dict({
        "library": {"root": str(tmp_path / "lib"), "folders": ["sfx\\lightsabers", "./music/"],
                    "exclude_folders": ["music/old"]},
        "storage": {"data_dir": str(tmp_path / "data")},
    })
    assert cfg.folders == ["sfx/lightsabers", "music"]
    assert cfg.exclude_folders == ["music/old"]


@pytest.mark.parametrize("library, message", [
    ({"folders": "sfx"}, "must be a list"),
    ({"folders": [""]}, "not a folder inside"),
    ({"folders": ["../elsewhere"]}, "not a folder inside"),
    ({"folders": ["C:/sounds"]}, "not a folder inside"),
    ({"exclude_folders": ["/sounds"]}, "not a folder inside"),
    ({"folders": ["a/b"], "exclude_folders": ["a"]}, "leaves out every one"),
])
def test_config_rejects_bad_folders(tmp_path, library, message):
    data = {"library": {"root": str(tmp_path / "lib"), **library},
            "storage": {"data_dir": str(tmp_path / "data")}}
    with pytest.raises(config.ConfigError, match=message):
        config.from_dict(data)


def test_in_library_matches_whole_segments(cfg):
    assert config.in_library(cfg, "anything/at all.wav")
    cfg.folders, cfg.exclude_folders = ["sfx"], ["sfx/old"]
    assert config.in_library(cfg, "sfx/a.wav")
    assert not config.in_library(cfg, "sfx2/a.wav")
    assert not config.in_library(cfg, "sfx/old/a.wav")
    assert config.in_library(cfg, "SFX/a.wav") == (sys.platform == "win32")


def test_data_dir_may_sit_beside_the_chosen_folders(cfg, library):
    cfg.data_dir = library / "catalog"
    with pytest.raises(config.ConfigError, match="inside library.root"):
        config.check_data_dir(cfg)
    cfg.folders = ["sfx"]
    config.check_data_dir(cfg)
    for inside in (library, library / "sfx", library / "sfx/catalog"):
        cfg.data_dir = inside
        with pytest.raises(config.ConfigError, match="inside library.root"):
            config.check_data_dir(cfg)
    cfg.folders, cfg.data_dir = ["catalog/sounds"], library / "catalog"
    (library / "catalog/sounds").mkdir(parents=True)
    with pytest.raises(config.ConfigError, match="inside library.root"):
        config.check_data_dir(cfg)


# --------------------------------------------------------------------------- scan


def test_scan_lists_only_the_chosen_folders(bank, library, monkeypatch):
    seen = _listed(monkeypatch)
    result = scan.scan_library(bank)
    assert [f.rel_path for f in result.audio] == _chosen_files()
    assert result.errors == [] and result.archives == []
    wanted = [os.path.normcase(str(library / d)) for d in ODD]
    assert all(any(p == w or p.startswith(w + os.sep) for w in wanted) for p in seen), seen


def test_scan_leaves_excluded_folders_out(bank):
    bank.exclude_folders = [f"{ODD[0]}/old", ODD[1]]
    paths = [f.rel_path for f in scan.scan_library(bank).audio]
    assert paths == sorted(set(_chosen_files()) - {f"{ODD[0]}/old/b.wav", f"{ODD[1]}/a1.wav"})
    bank.folders = []  # exclusion also works on the whole root
    paths = [f.rel_path for f in scan.scan_library(bank).audio]
    assert f"{OTHER}/c.wav" in paths and f"{ODD[1]}/a1.wav" not in paths


def test_scan_lists_a_nested_choice_once(bank):
    bank.folders = [f"{ODD[0]}/old", ODD[0], ODD[0]]
    assert [f.rel_path for f in scan.scan_library(bank).audio] == _chosen_files([ODD[0]])


def test_scan_reports_a_chosen_folder_that_is_not_there(bank):
    bank.folders = [ODD[2], "extra/Typo"]
    result = scan.scan_library(bank)
    assert [f.rel_path for f in result.audio] == _chosen_files([ODD[2]])
    assert result.errors == [("extra/Typo", scan.FOLDER_NOT_FOUND)]


@pytest.mark.skipif(sys.platform != "win32", reason="needs a case-insensitive filesystem")
def test_scan_uses_the_spelling_on_disk(bank):
    bank.folders = ["EXTRA/hum+buzz"]
    assert [f.rel_path for f in scan.scan_library(bank).audio] == _chosen_files([ODD[2]])


# --------------------------------------------------------------------------- index


def test_index_keeps_to_the_chosen_folders(bank):
    summary = sync.run_index(bank)
    assert summary.scanned == summary.analyzed == len(_chosen_files())
    assert sorted(_rows(bank)) == _chosen_files()


def test_a_folder_no_longer_chosen_keeps_its_analysis(bank, monkeypatch):
    monkeypatch.setattr(sync, "MASS_MISSING_MIN", 1)  # a choice is not a half-mounted share
    sync.run_index(bank)
    gone = f"{ODD[0]}/a0.wav"
    conn = db.open_catalog(bank)
    hashed = conn.execute("SELECT content_hash FROM assets WHERE rel_path=?", (gone,)).fetchone()[0]
    conn.execute(
        "INSERT INTO ledger.decisions(content_hash, rel_path, project, usage_key, verdict, "
        "decided_by, decided_at) VALUES (?, ?, 'game', 'sfx.a', 'approved', 'me', 'now')",
        (hashed, gone),
    )
    conn.close()

    bank.folders = ODD[2:]
    lines: list[str] = []
    summary = sync.run_index(bank, progress=lines.append)
    assert summary.missing == 3 and summary.analyzed == 0 and summary.errors == 0
    assert any("3 of them in folders no longer chosen" in line for line in lines)
    assert {p for p, s in _rows(bank).items() if s == "active"} == set(_chosen_files(ODD[2:]))
    assert _rows(bank)[gone] == "missing"

    bank.folders = list(ODD)
    summary = sync.run_index(bank)
    assert (summary.added, summary.missing, summary.analyzed) == (0, 0, 0)
    assert set(_rows(bank).values()) == {"active"}
    conn = db.open_catalog(bank)
    assert conn.execute("SELECT count(*) FROM ledger.decisions").fetchone()[0] == 1
    conn.close()


def test_a_chosen_folder_that_is_gone_marks_nothing_missing(bank, library, calls):
    sync.run_index(bank)
    shutil.move(library / ODD[0], library / "extra/moved away")
    summary = sync.run_index(bank)
    assert summary.errors == 1 and summary.missing == 0
    assert set(_rows(bank).values()) == {"active"}

    # Choosing it under its new name moves the analysis along, without reading a file.
    bank.folders = ["extra/moved away", *ODD[1:]]
    calls.clear()
    summary = sync.run_index(bank)
    assert (summary.moved, summary.added, summary.missing) == (2, 0, 0)
    assert calls["read"] == 0
    assert "extra/moved away/old/b.wav" in _rows(bank)


def test_no_chosen_folder_found_stops_the_run(bank):
    sync.run_index(bank)
    bank.folders = ["extra/Typo", "also/not there"]
    with pytest.raises(sync.LibraryUnavailable, match="extra/Typo"):
        sync.run_index(bank)
    assert set(_rows(bank).values()) == {"active"}


def test_missing_folders_are_told(bank):
    bank.folders = [ODD[2], "extra/Typo"]
    bank.exclude_folders = ["extra/Tyop"]
    lines: list[str] = []
    sync.run_index(bank, progress=lines.append)
    assert any("extra/Typo" in line and "not found" in line for line in lines)
    assert any("excluded folder not found: extra/Tyop" in line for line in lines)
    assert status.folders_note(bank) == "folder not found: extra/Typo, extra/Tyop"
    conn = db.open_catalog(bank)
    try:
        chosen = status.catalog_status(bank, conn)["chosen_folders"]
    finally:
        conn.close()
    assert chosen["not_found"] == ["extra/Typo", "extra/Tyop"]


# --------------------------------------------------------------------------- foley browse


@pytest.fixture
def served(bank):
    """The indexed library behind a server on this computer."""
    sync.run_index(bank, workers=1)
    server = browse.make_server(bank, "127.0.0.1", 0)
    server.app.check_interval_s = 0.0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield bank, server
    finally:
        server.shutdown()
        server.server_close()


def _post(server, expect=200, **body):
    return get_json(server, "/api/folders", expect=expect, method="POST", body=body)


def _paths(server) -> list[str]:
    return sorted(r["path"] for r in get_json(server, "/api/list?limit=1000")["results"])


def test_folders_are_listed_removed_and_added_back(served, calls):
    cfg, server = served
    view = get_json(server, "/api/folders")
    assert [f["path"] for f in view["folders"]] == sorted(ODD, key=str.casefold)
    assert {f["path"]: f["sounds"] for f in view["folders"]}[ODD[0]] == 2
    assert all(f["found"] for f in view["folders"])
    calls.clear()

    view = _post(server, remove=ODD[0])
    assert view["applied"] is True
    assert ODD[0] not in [f["path"] for f in view["folders"]]
    assert _paths(server) == _chosen_files(ODD[1:])
    assert _rows(cfg)[f"{ODD[0]}/a0.wav"] == "missing"
    status_ = get_json(server, "/api/status")
    assert status_["assets"]["missing"] == 0  # left out, not lost
    assert status_["folders_editable"] is True

    view = _post(server, add=str(cfg.abs_path(ODD[0])))  # an absolute path works too
    assert view["applied"] is True
    assert _paths(server) == _chosen_files()
    assert not calls["read"]  # nothing is analysed again


def test_an_added_folder_is_saved_and_scanned_on_request(served, tmp_path):
    cfg, server = served
    view = _post(server, add=OTHER)
    assert {f["path"]: f["sounds"] for f in view["folders"]}[OTHER] == 0
    assert f"{OTHER}/c.wav" not in _paths(server)
    sync.run_index(cfg, workers=1)
    assert f"{OTHER}/c.wav" in _paths(server)

    # every other command reads the same choice; the TOML stays the start value
    toml = tmp_path / "foley.toml"
    toml.write_text(
        f"[library]\nroot = '{cfg.library_root}'\nfolders = ['{ODD[1]}']\n"
        f"[storage]\ndata_dir = '{cfg.data_dir}'\n", encoding="utf-8")
    assert set(config.load(toml).folders) == {*ODD, OTHER}
    (cfg.data_dir / config.FOLDERS_FILE).unlink()
    assert config.load(toml).folders == [ODD[1]]


def test_a_parent_replaces_its_chosen_folders(served):
    _, server = served
    view = _post(server, add="extra")
    assert [f["path"] for f in view["folders"]] == ["extra"]


def test_folder_changes_that_are_refused(served, tmp_path):
    cfg, server = served
    (tmp_path / "outside").mkdir()
    for body, code in (
        ({"add": str(tmp_path / "outside")}, 400),
        ({"add": "../outside"}, 400),
        ({"add": str(cfg.library_root)}, 400),
        ({"add": "extra/no such folder"}, 400),
        ({"add": "  "}, 400),
        ({"add": f"{ODD[0]}/old"}, 409),  # already in the library
        ({"remove": OTHER}, 404),
        ({}, 400),
    ):
        assert _post(server, expect=code, **body)["error"]
    for folder in ODD[1:]:
        _post(server, remove=folder)
    assert _post(server, expect=409, remove=ODD[0])["error"]
    assert cfg.folders == [ODD[0]]


def test_narrowing_the_whole_root_needs_a_yes(served):
    cfg, server = served
    cfg.folders = []
    sync.run_index(cfg, workers=1)
    everything = _paths(server)
    assert f"{OTHER}/c.wav" in everything
    assert "narrow" in _post(server, expect=409, add=ODD[0])["error"]
    assert cfg.folders == [] and _paths(server) == everything
    assert not (cfg.data_dir / config.FOLDERS_FILE).exists()
    _post(server, add=ODD[0], narrow=True)
    assert _paths(server) == _chosen_files(ODD[:1])


def test_folders_stay_put_while_a_scan_holds_the_lock(served, monkeypatch):
    cfg, server = served

    def locked(_):
        raise sync.IndexLocked("busy")

    monkeypatch.setattr(sync, "apply_choice", locked)
    assert _post(server, remove=ODD[0])["applied"] is False
    assert _paths(server) == _chosen_files(ODD[1:])  # hidden at once all the same


def test_only_a_page_on_this_computer_changes_folders(served):
    cfg, server = served
    server.app.allowed_hosts = {*server.app.allowed_hosts, "somebox"}
    elsewhere = {"Host": "somebox"}
    assert get_json(server, "/api/status", headers=elsewhere)["folders_editable"] is False
    get_json(server, "/api/folders", expect=403, headers=elsewhere)
    get_json(server, "/api/folders/pick", expect=403, method="POST", headers=elsewhere)

    server.app.local_only = False  # as when bound to the network
    get_json(server, "/api/folders", expect=403)
    _post(server, expect=403, remove=ODD[0])
    assert cfg.folders == ODD
    assert browse.BrowseApp(cfg, "0.0.0.0").local_only is False


def test_the_folder_dialog_answers_with_the_picked_path(served):
    cfg, server = served
    server.app.pick_folder = lambda initial: str(initial / "extra")
    picked = get_json(server, "/api/folders/pick", method="POST")
    assert picked == {"path": str(cfg.library_root / "extra")}
