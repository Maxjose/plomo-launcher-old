#!/usr/bin/env python3
"""Uploads PLOMO CDN files to the VPS over SSH (no boto3 or rclone required).

Settings live in vps-config.json (never committed, see vps-config.example.json), or in the environment:
  PLOMO_VPS_HOST, PLOMO_VPS_USER, PLOMO_VPS_PORT, PLOMO_VPS_KEY, PLOMO_VPS_REMOTE_ROOT.
  PLOMO_VPS_CONFIG points to another config file.

  vps_sync.py check                          SSH connection and writable remote directory work
  vps_sync.py sync <folder> <prefix>         upload new/changed files under <remote_root>/<prefix>/
  vps_sync.py put <file> <key> [--content-type T]   atomically upload a single file
"""

import argparse
import hashlib
import io
import json
import os
import posixpath
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

CONFIG_NAME = "vps-config.json"
PLACEHOLDER_MARKERS = ("<", "TU_IP", "RUTA_A_TU_LLAVE")


class ConfigError(Exception):
    pass


def find_config_file() -> Path | None:
    explicit = os.environ.get("PLOMO_VPS_CONFIG")
    if explicit:
        return Path(explicit)
    here = Path(__file__).resolve().parent
    for folder in [here, *list(here.parents)[:4]]:
        for candidate in (folder / CONFIG_NAME, folder / "tools" / CONFIG_NAME):
            if candidate.is_file():
                return candidate
    return None


def load_settings() -> dict:
    settings: dict = {}
    path = find_config_file()
    if path is not None:
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            raise ConfigError(f"No se pudo leer {path}: {error}")
    env = {
        "host": "PLOMO_VPS_HOST",
        "user": "PLOMO_VPS_USER",
        "port": "PLOMO_VPS_PORT",
        "key_path": "PLOMO_VPS_KEY",
        "remote_root": "PLOMO_VPS_REMOTE_ROOT",
    }
    for key, name in env.items():
        if os.environ.get(name):
            settings[key] = os.environ[name]
    settings.setdefault("user", "root")
    settings.setdefault("port", 22)
    settings.setdefault("remote_root", "/srv/plomo-cdn")

    required = ("host", "user", "key_path", "remote_root")
    missing = [k for k in required if not str(settings.get(k, "")).strip()]
    if missing:
        where = path if path else f"{CONFIG_NAME} (no se encontro)"
        raise ConfigError(
            f"Faltan datos del VPS ({', '.join(missing)}). Rellena {where}; hay una plantilla en vps-config.example.json."
        )
    for key in required:
        if any(marker in str(settings[key]) for marker in PLACEHOLDER_MARKERS):
            raise ConfigError(f"El campo '{key}' de {path} sigue con el texto de ejemplo: ponle el valor real.")
    key_file = Path(str(settings["key_path"]))
    if not key_file.is_file():
        raise ConfigError(f"No existe la llave SSH configurada: {key_file}")
    return settings


def ssh_base(settings: dict) -> list[str]:
    return [
        "ssh",
        "-i",
        str(settings["key_path"]),
        "-p",
        str(settings["port"]),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        f"{settings['user']}@{settings['host']}",
    ]


def run_ssh(settings: dict, remote_cmd: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*ssh_base(settings), remote_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def cmd_check(settings: dict) -> int:
    root = str(settings["remote_root"]).rstrip("/")
    res = run_ssh(settings, f"mkdir -p {shlex.quote(root)} && test -w {shlex.quote(root)} && echo OK")
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"No se pudo conectar o escribir en {root} del VPS: {err}")
    print(f"OK: conexion SSH verificada ({settings['user']}@{settings['host']}:{root})")
    return 0


def remote_hashes(settings: dict, target_dir: str) -> dict[str, str]:
    # Compute sha256 of every file under target_dir in a single SSH call.
    cmd = (
        f"if [ -d {shlex.quote(target_dir)} ]; then "
        f"cd {shlex.quote(target_dir)} && find . -type f -print0 | xargs -0 -r sha256sum; "
        f"fi"
    )
    res = run_ssh(settings, cmd)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"Error listando archivos remotos en {target_dir}: {err}")
    hashes: dict[str, str] = {}
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        if len(line) < 67:
            continue
        digest = line[:64].lower()
        rel = line[66:].lstrip("./")
        if rel:
            hashes[rel] = digest
    return hashes


def cmd_sync(settings: dict, folder: Path, prefix: str) -> int:
    if not folder.is_dir():
        raise SystemExit(f"No existe la carpeta local: {folder}")
    clean_prefix = prefix.strip("/")
    root = str(settings["remote_root"]).rstrip("/")
    target_dir = f"{root}/{clean_prefix}" if clean_prefix else root

    existing = remote_hashes(settings, target_dir)
    to_upload: list[tuple[Path, str]] = []
    skipped = 0
    total_bytes = 0

    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder).as_posix()
        digest = sha256_file(path)
        if existing.get(rel) == digest:
            skipped += 1
        else:
            to_upload.append((path, rel))
            total_bytes += path.stat().st_size

    if not to_upload:
        print(f"Sync {clean_prefix}: 0 archivos por subir ({skipped} ya actualizados en el VPS).")
        return 0

    mb = total_bytes / (1024 * 1024)
    print(f"Sync {clean_prefix}: subiendo {len(to_upload)} archivos ({mb:.1f} MB), omitiendo {skipped} sin cambios...")

    remote_cmd = f"mkdir -p {shlex.quote(target_dir)} && tar -xzf - --no-same-owner -C {shlex.quote(target_dir)}"
    proc = subprocess.Popen(
        [*ssh_base(settings), remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|gz", compresslevel=1) as tar:
            for local_path, rel in to_upload:
                info = tar.gettarinfo(str(local_path), arcname=rel)
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with local_path.open("rb") as fh:
                    tar.addfile(info, fh)
    finally:
        proc.stdin.close()

    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"Fallo la subida por SSH a {target_dir}: {err}")

    print(f"Sync {clean_prefix}: listo ({len(to_upload)} subidos, {skipped} omitidos).")
    return 0


def cmd_put(settings: dict, file_path: Path, key: str) -> int:
    if not file_path.is_file():
        raise SystemExit(f"No existe el archivo local: {file_path}")
    clean_key = key.lstrip("/")
    root = str(settings["remote_root"]).rstrip("/")
    remote_path = f"{root}/{clean_key}"
    remote_dir = posixpath.dirname(remote_path)
    tmp_path = f"{remote_path}.tmp.{os.getpid()}"

    data = file_path.read_bytes()
    remote_cmd = (
        f"mkdir -p {shlex.quote(remote_dir)} && "
        f"cat > {shlex.quote(tmp_path)} && "
        f"chmod 0644 {shlex.quote(tmp_path)} && "
        f"mv -f {shlex.quote(tmp_path)} {shlex.quote(remote_path)}"
    )
    proc = subprocess.Popen(
        [*ssh_base(settings), remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _, stderr = proc.communicate(input=data)
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"Fallo la subida de {clean_key}: {err}")

    print(f"OK: subido {clean_key} ({len(data)} bytes)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("folder", type=Path)
    p_sync.add_argument("prefix")
    p_put = sub.add_parser("put")
    p_put.add_argument("file", type=Path)
    p_put.add_argument("key")
    p_put.add_argument("--content-type", default=None, help="ignored (Nginx detects MIME type by extension)")

    args = parser.parse_args()
    try:
        settings = load_settings()
    except ConfigError as error:
        raise SystemExit(str(error))

    if args.command == "check":
        return cmd_check(settings)
    if args.command == "sync":
        return cmd_sync(settings, args.folder, args.prefix)
    if args.command == "put":
        return cmd_put(settings, args.file, args.key)
    return 1


if __name__ == "__main__":
    sys.exit(main())
