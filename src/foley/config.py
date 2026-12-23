"""Loading foley.toml.

Every studio-specific value (library root, quarantine, pack priorities) comes from
config, never from code, so the repo stays publishable.

clap_checkpoints(cfg) -> list[str]: the [models] clap names the indexer computes
(cfg.models_clap, or every foley.models.clap.CLAP_CHECKPOINTS entry when it is empty).

Helpers shared with callers: parse_hhmm(value) -> "HH:MM" (ValueError if not a 24-hour
time) and normalize_host(name) -> the lowercase host without port, brackets or trailing dot.

[mcp] (the shared MCP endpoint that `foley browse` serves at /mcp; docs/design.md, "One
shared server"): enabled (bool, default false) -> cfg.mcp_enabled; project_roots (list of
folder paths) -> cfg.mcp_project_roots, the only folders `import_to_project` may write
under when called through that endpoint. in_project_roots(cfg, path) -> bool tells whether
a path lies in (or is) one of them, comparing real, case-normalized paths.

[library] folders and exclude_folders (lists of library-relative folders, default empty)
-> cfg.folders / cfg.exclude_folders: which part of the root is the library. With folders
set, only those (and their subfolders) belong to it; exclude_folders are left out, also
inside a chosen one. in_library(cfg, rel_path) -> bool answers that for one path, matching
whole path segments, case-insensitively where the filesystem usually is (Windows).
library_filter(cfg) is the same question as a function of rel_path, for many paths.
save_folders(cfg, folders) writes data_dir/folders.json, the choice made in
`foley browse`; load() lets it replace [library] folders, so every command agrees.

[library] no_redistribute (list of library-relative folders, default empty) ->
cfg.no_redistribute: files whose licence allows use only inside a product, never
distribution on their own (for example sound-effect services whose terms forbid passing
the files on standalone or as part of a library). redistributable(cfg, rel_path) -> bool
is False for a file in (or under) one of them, compared case-insensitively by whole path
segments. Any feature that hands library files to people outside the studio's own
products (export, download bundles, sharing links, a public server) must leave out every
file for which it is False.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

AUDIO_EXTENSIONS = frozenset({".wav", ".flac", ".ogg", ".mp3", ".aif", ".aiff"})
ARCHIVE_EXTENSIONS = frozenset({".zip", ".rar", ".7z"})


class ConfigError(Exception):
    pass


def default_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "Foley"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "foley"


@dataclass
class Config:
    library_root: Path
    data_dir: Path = field(default_factory=default_data_dir)
    pack_roots: list[str] = field(default_factory=lambda: ["packs"])
    settle_minutes: float = 10.0
    folders: list[str] = field(default_factory=list)  # [library] folders: empty = all
    exclude_folders: list[str] = field(default_factory=list)  # [library] exclude_folders
    no_redistribute: list[str] = field(default_factory=list)
    prune_missing_days: float = 30.0
    quarantine_root: Path | None = None
    dedupe_retention_days: float = 30.0
    dedupe_keep_priority: list[str] = field(default_factory=list)
    testset: Path | None = None
    search_clap_model: str | None = None  # [search] clap_model (else meta, [models], default)
    search_blend_weight: float | None = None  # [search] blend_weight 0..1 (else meta, 0.5)
    browse_loudness_target_lufs: float = -20.0  # [browse] loudness_target_lufs
    browse_host: str = "127.0.0.1"  # [browse] host
    browse_port: int = 8765  # [browse] port
    browse_allowed_hosts: list[str] = field(default_factory=list)  # [browse] allowed_hosts
    browse_brand_dir: Path | None = None  # [browse] brand_dir: logo.png / wordmark.png
    schedule_enabled: bool = False  # [schedule] enabled
    schedule_time: str = "03:00"  # [schedule] time: "HH:MM", local time on the server
    schedule_catch_up: bool = True  # [schedule] catch_up
    schedule_startup_delay_minutes: float = 5.0  # [schedule] startup_delay_minutes
    models_enabled: bool = True  # [models] enabled: tags + embeddings in a plain `foley index`
    models_device: str = "auto"  # [models] device: auto | cuda | cpu
    # [models] clap: CLAP checkpoints the indexer computes; empty = all of them
    models_clap: list[str] = field(default_factory=list)
    mcp_enabled: bool = False  # [mcp] enabled: serve /mcp from `foley browse`
    # [mcp] project_roots: where import_to_project may write through /mcp
    mcp_project_roots: list[Path] = field(default_factory=list)
    source: Path | None = None  # the file this config was loaded from

    @property
    def catalog_path(self) -> Path:
        return self.data_dir / "catalog.db"

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.db"

    @property
    def image_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "index.lock"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.image_dir.mkdir(parents=True, exist_ok=True)

    def abs_path(self, rel_path: str) -> Path:
        """Library-relative path (forward slashes) to an absolute path."""
        return self.library_root.joinpath(*rel_path.split("/"))

    def rel_path(self, path: Path) -> str:
        """Absolute path under the library root to its catalog form (forward slashes)."""
        return path.relative_to(self.library_root).as_posix()


def _path(value: str | None) -> Path | None:
    return Path(value) if value else None


_HHMM = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


def parse_hhmm(value) -> str:
    """A 24-hour "H:MM" / "HH:MM" time of day, normalized to "HH:MM"; ValueError if bad."""
    m = _HHMM.fullmatch(value.strip()) if isinstance(value, str) else None
    if not m:
        raise ValueError(f'expected a 24-hour time like "03:00", got {value!r}')
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def normalize_host(value: str) -> str:
    """A host name or IP as compared with a Host header: lowercase, without port,
    brackets or trailing dot."""
    text = str(value).strip().lower()
    if text.startswith("["):
        text = text[1 : text.find("]")] if "]" in text else text[1:]
    elif text.count(":") == 1:
        text = text.rsplit(":", 1)[0]
    return text.rstrip(".")


def _bool(value, key: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be true or false, got {value!r}")
    return value


def _folders(value, key: str) -> list[str]:
    """Library-relative folders in catalog form (forward slashes, no leading "./")."""
    if not isinstance(value, list) or not all(isinstance(d, str) for d in value):
        raise ConfigError(f"{key} must be a list of library-relative folder paths")
    out = []
    for text in value:
        folder = text.strip().replace("\\", "/")
        parts = [p for p in folder.split("/") if p not in ("", ".")]
        if not parts or ".." in parts or folder.startswith("/") or PureWindowsPath(folder).drive:
            raise ConfigError(
                f"{key}: {text!r} is not a folder inside the library; give it relative to "
                'library.root, such as "sfx/impacts"'
            )
        out.append("/".join(parts))
    return list(dict.fromkeys(out))


def from_dict(data: dict, source: Path | None = None) -> Config:
    library = data.get("library", {})
    storage = data.get("storage", {})
    prune = data.get("prune", {})
    dedupe = data.get("dedupe", {})
    evaluation = data.get("eval", {})
    browse = data.get("browse", {})
    schedule = data.get("schedule", {})
    root = library.get("root")
    if not root:
        raise ConfigError("library.root is not set")
    cfg = Config(library_root=Path(root))
    if storage.get("data_dir"):
        cfg.data_dir = Path(storage["data_dir"])
    cfg.pack_roots = list(library.get("pack_roots", cfg.pack_roots))
    cfg.settle_minutes = float(library.get("settle_minutes", cfg.settle_minutes))
    cfg.folders = _folders(library.get("folders", []), "library.folders")
    cfg.exclude_folders = _folders(library.get("exclude_folders", []),
                                   "library.exclude_folders")
    if cfg.folders and not any(in_library(cfg, d) for d in cfg.folders):
        raise ConfigError("library.exclude_folders leaves out every one of library.folders")
    no_redist = library.get("no_redistribute", [])
    if not isinstance(no_redist, list) or not all(
            isinstance(d, str) and d.strip() for d in no_redist):
        raise ConfigError("library.no_redistribute must be a list of library-relative "
                          "folder paths")
    cfg.no_redistribute = [d.strip() for d in no_redist]
    cfg.prune_missing_days = float(prune.get("missing_days", cfg.prune_missing_days))
    cfg.quarantine_root = _path(dedupe.get("quarantine_root"))
    cfg.dedupe_retention_days = float(dedupe.get("retention_days", cfg.dedupe_retention_days))
    cfg.dedupe_keep_priority = list(dedupe.get("keep_priority", []))
    cfg.testset = _path(evaluation.get("testset"))
    search = data.get("search", {})
    clap = search.get("clap_model")
    if clap is not None and (not isinstance(clap, str) or not clap.strip()):
        raise ConfigError(f"search.clap_model must be a checkpoint name, got {clap!r}")
    cfg.search_clap_model = clap.strip() if clap else None
    weight = search.get("blend_weight")
    if weight is not None:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) \
                or not 0 <= weight <= 1:
            raise ConfigError(f"search.blend_weight must be between 0 and 1, got {weight!r}")
        cfg.search_blend_weight = float(weight)
    cfg.browse_loudness_target_lufs = float(
        browse.get("loudness_target_lufs", cfg.browse_loudness_target_lufs)
    )
    cfg.browse_host = str(browse.get("host", cfg.browse_host)).strip() or cfg.browse_host
    port = browse.get("port", cfg.browse_port)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ConfigError(f"browse.port must be a port number (0-65535), got {port!r}")
    cfg.browse_port = port
    hosts = browse.get("allowed_hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        raise ConfigError("browse.allowed_hosts must be a list of host names")
    cfg.browse_allowed_hosts = [n for n in (normalize_host(h) for h in hosts) if n]
    brand = browse.get("brand_dir")
    if brand is not None and not isinstance(brand, str):
        raise ConfigError(f"browse.brand_dir must be a folder path, got {brand!r}")
    cfg.browse_brand_dir = _path(brand.strip() if brand else None)
    cfg.schedule_enabled = _bool(schedule.get("enabled", cfg.schedule_enabled),
                                 "schedule.enabled")
    try:
        cfg.schedule_time = parse_hhmm(schedule.get("time", cfg.schedule_time))
    except ValueError as e:
        raise ConfigError(f"schedule.time: {e}") from None
    cfg.schedule_catch_up = _bool(schedule.get("catch_up", cfg.schedule_catch_up),
                                  "schedule.catch_up")
    delay = schedule.get("startup_delay_minutes", cfg.schedule_startup_delay_minutes)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0:
        raise ConfigError(f"schedule.startup_delay_minutes must be >= 0, got {delay!r}")
    cfg.schedule_startup_delay_minutes = float(delay)
    _models(cfg, data.get("models", {}))
    _mcp(cfg, data.get("mcp", {}))
    cfg.source = source
    check_data_dir(cfg)
    return cfg


def clap_checkpoints(cfg) -> list[str]:
    from foley.models.clap import CLAP_CHECKPOINTS

    return list(getattr(cfg, "models_clap", None) or CLAP_CHECKPOINTS)


def _models(cfg: Config, models: dict) -> None:
    from foley.models.clap import CLAP_CHECKPOINTS

    cfg.models_enabled = _bool(models.get("enabled", cfg.models_enabled), "models.enabled")
    device = models.get("device", cfg.models_device)
    if not isinstance(device, str) or not device.strip():
        raise ConfigError(f"models.device must be auto, cuda or cpu, got {device!r}")
    cfg.models_device = device.strip().lower()
    clap = models.get("clap", cfg.models_clap)
    if isinstance(clap, str):
        clap = [clap]
    if not isinstance(clap, list) or not all(isinstance(c, str) for c in clap):
        raise ConfigError("models.clap must be a list of CLAP checkpoint names")
    unknown = [c for c in clap if c not in CLAP_CHECKPOINTS]
    if unknown:
        raise ConfigError(
            f"models.clap: unknown checkpoint(s) {unknown}; known: {', '.join(CLAP_CHECKPOINTS)}"
        )
    cfg.models_clap = list(dict.fromkeys(clap))


def _mcp(cfg: Config, mcp: dict) -> None:
    cfg.mcp_enabled = _bool(mcp.get("enabled", cfg.mcp_enabled), "mcp.enabled")
    roots = mcp.get("project_roots", [])
    if not isinstance(roots, list) or not all(isinstance(r, str) and r.strip() for r in roots):
        raise ConfigError("mcp.project_roots must be a list of folder paths")
    cfg.mcp_project_roots = [Path(r.strip()) for r in roots]


def in_project_roots(cfg: Config, path: Path) -> bool:
    """Whether `path` is one of [mcp] project_roots or lies inside one."""
    return any(_inside(Path(path), root) for root in cfg.mcp_project_roots)


def _segments(rel_path: str) -> list[str]:
    return [p.casefold() for p in rel_path.replace("\\", "/").split("/") if p and p != "."]


def path_key(rel_path: str) -> tuple[str, ...]:
    """A library-relative path as compared with [library] folders: its segments, case
    folded on Windows only."""
    parts = rel_path.replace("\\", "/").split("/")
    return tuple(os.path.normcase(p) for p in parts if p and p != ".")


def library_filter(cfg: Config) -> Callable[[str], bool]:
    """Whether a rel_path (a file or folder) belongs to the library: in (or under) one of
    [library] folders when any are set, and not in (or under) one of exclude_folders."""
    chosen = [path_key(d) for d in cfg.folders]
    left_out = [path_key(d) for d in cfg.exclude_folders]
    if not chosen and not left_out:
        return lambda rel_path: True

    def keep(rel_path: str) -> bool:
        parts = path_key(rel_path)
        if chosen and not any(parts[: len(k)] == k for k in chosen):
            return False
        return not any(parts[: len(k)] == k for k in left_out)

    return keep


def in_library(cfg: Config, rel_path: str) -> bool:
    return library_filter(cfg)(rel_path)


FOLDERS_FILE = "folders.json"


def save_folders(cfg: Config, folders: list[str]) -> None:
    """Remember the folders chosen in the browser; they replace [library] folders."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.data_dir / FOLDERS_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"folders": folders}, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def _apply_saved_folders(cfg: Config) -> None:
    path = cfg.data_dir / FOLDERS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        folders = _folders(data["folders"], f"{path}: folders")
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ConfigError(
            f"cannot read {path} ({e}); delete it to go back to [library] folders"
        ) from e
    if folders:
        cfg.folders = folders
        check_data_dir(cfg)


def redistributable(cfg: Config, rel_path: str) -> bool:
    """False when `rel_path` lies in (or under) one of [library] no_redistribute."""
    parts = _segments(rel_path)
    for folder in cfg.no_redistribute:
        prefix = _segments(folder)
        if prefix and parts[: len(prefix)] == prefix:
            return False
    return True


def _inside(child: Path, parent: Path) -> bool:
    c = os.path.normcase(os.path.realpath(child))
    p = os.path.normcase(os.path.realpath(parent)).rstrip("\\/")
    return c == p or c.startswith(p + os.sep)


def check_data_dir(cfg: Config) -> None:
    """Refuse a data_dir (catalog, ledger, image cache) inside the library: Foley never
    writes to it. The library is the root, or the part of it that [library] folders and
    exclude_folders leave: with a whole drive as the root, the data_dir may sit on that
    drive beside the chosen folders (never in one, never around one)."""
    if not _inside(cfg.data_dir, cfg.library_root):
        return
    if cfg.folders or cfg.exclude_folders:
        rel = os.path.relpath(os.path.realpath(cfg.data_dir),
                              os.path.realpath(cfg.library_root))
        holds = any(_inside(cfg.abs_path(d), cfg.data_dir) for d in cfg.folders)
        if rel != "." and not holds and not in_library(cfg, rel):
            return
    raise ConfigError(
        f"storage.data_dir ({cfg.data_dir}) is inside library.root ({cfg.library_root}); "
        "put the catalog on local disk outside the library"
    )


def find_config_file(explicit: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    elif os.environ.get("FOLEY_CONFIG"):
        candidates.append(Path(os.environ["FOLEY_CONFIG"]))
    else:
        candidates += [Path.cwd() / "foley.toml", default_data_dir() / "foley.toml"]
    for path in candidates:
        if path.is_file():
            return path
    tried = ", ".join(str(p) for p in candidates)
    raise ConfigError(f"no foley.toml found (tried {tried}); copy foley.toml.example")


def load(explicit: str | Path | None = None) -> Config:
    path = find_config_file(explicit)
    with path.open("rb") as f:
        cfg = from_dict(tomllib.load(f), source=path)
    _apply_saved_folders(cfg)
    return cfg
