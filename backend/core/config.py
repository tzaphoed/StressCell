"""Laden der config.toml. Pfade werden relativ zur Datei aufgelöst."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import sys

# Als exe (PyInstaller) liegen Config, Oberfläche und Daten neben der exe, nicht im entpackten Code.
if getattr(sys, "frozen", False):
    BACKEND_DIR = Path(sys.executable).resolve().parent / "backend"
else:
    BACKEND_DIR = Path(__file__).resolve().parent.parent


def load_config(path: str | os.PathLike | None = None) -> dict:
    path = Path(path or os.environ.get("STRESSCELL_CONFIG") or BACKEND_DIR / "config.toml").resolve()
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    resolve_paths(cfg, path.parent)
    cfg["paths"]["config"] = path
    return cfg


def missing_keys(cfg: dict, template: Path | None = None) -> list[str]:
    """Einträge, die die mitgelieferte Vorlage hat und die Config nicht (alte Config in neue Version kopiert).
    Vorlage: config.default.toml neben config.toml."""
    template = template or Path(cfg["paths"]["config"]).parent / "config.default.toml"
    try:
        with open(template, "rb") as f:
            ref = tomllib.load(f)
    except OSError:
        return []

    out = []

    def walk(r, c, prefix):
        for k, v in r.items():
            name = f"{prefix}{k}"
            if k not in c:
                out.append(f"[{prefix.rstrip('.')}] {k}" if prefix else f"[{k}]")
            elif isinstance(v, dict) and isinstance(c.get(k), dict):
                walk(v, c[k], name + ".")
    walk({k: v for k, v in ref.items() if k not in ("paths", "sim")}, cfg, "")
    return out


def resolve_paths(cfg: dict, root: Path) -> None:
    for key in ("data_dir", "log_dir", "calibration_dir", "sequence_dir"):
        raw = os.path.expandvars(os.path.expanduser(str(cfg["paths"][key])))
        if os.name != "nt" and len(raw) > 2 and raw[1] == ":":
            raw = raw[2:].lstrip("/\\") or "."            # Windows-Laufwerk auf anderen Systemen: relativ nehmen
        p = Path(raw)
        if not p.is_absolute():
            p = (root / p).resolve()
        p.mkdir(parents=True, exist_ok=True)
        cfg["paths"][key] = p
    (cfg["paths"]["log_dir"] / "cell").mkdir(exist_ok=True)
    seed_calibrations(cfg["paths"]["calibration_dir"])


def seed_calibrations(target: Path) -> None:
    """Kalibrierdateien aus dem Programmordner in den Datenordner kopieren, wenn sie dort fehlen.
    Vorhandene Dateien (auch geänderte, Tare, dF/dD) bleiben unangetastet."""
    import shutil
    source = BACKEND_DIR.parent / "calibrations"
    try:
        if source.resolve() == Path(target).resolve() or not source.is_dir():
            return
        for f in source.iterdir():
            if f.is_file() and not (Path(target) / f.name).exists():
                shutil.copy2(f, Path(target) / f.name)
    except OSError:
        pass
