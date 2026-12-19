#!/usr/bin/env python3
"""Build a PLOMO file manifest and optional HTTP payload from a Prism instance ZIP."""

import argparse
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path, PurePosixPath


MANAGED_DIRS = {
    "config", "defaultconfigs", "mods", "resourcepacks",
    "shaderpacks", "tacz", "scripts", "patchouli_books",
}
# kubejs and ESM are deliberately not distributed to players.
PACK_COMPONENTS = {"formatVersion": 1, "components": [
    {"important": True, "uid": "net.minecraft", "version": "1.20.1"},
    {"uid": "net.minecraftforge", "version": "47.4.16"},
]}
# Files the game or its mods rewrite on every start (video/shader settings, machine fingerprints). Publishing them
# would make the launcher offer an update after each session and overwrite the player's own settings.
# config/fml.toml is NOT excluded on purpose: it holds earlyWindowProvider = "PlomoEarlyLoading", without which Forge falls back to
# its own loading screen and the plomo-early-loading mod is never used.
EXCLUDED_FILES = {
    "config/embeddium-options.json",
    "config/embeddium-fingerprint.json",
    "config/oculus.properties",
    "config/asyncparticles/asyncparticles-mixin.properties",
    "config/fabric/indigo-renderer.properties",
}
# Client config that holds the server the PLOMO start screen connects to. Alpha builds point at the alpha server and
# releases at the real one, whatever address the source instance has.
# PLOMO 1.x uses config/plomo-client.toml; PLOMO 2.0 uses config/plomo/config.json.
CLIENT_CONFIG_TOML = "config/plomo-client.toml"
CLIENT_CONFIG_JSON = "config/plomo/config.json"
RELEASE_SERVER = "plomo.raidzone.online"
FML_CONFIG = "config/fml.toml"
_EARLY_PROVIDER = re.compile(r'^\s*earlyWindowProvider\s*=\s*"PlomoEarlyLoading"', re.MULTILINE)
_SERVER_LINE = re.compile(r'^(\s*serverAddress\s*=\s*)"[^"]*"', re.MULTILINE)


def set_server_address_toml(data: bytes, address: str) -> bytes:
    """Return the TOML client config with serverAddress replaced; fail if the line is not there."""
    text = data.decode("utf-8")
    new, count = _SERVER_LINE.subn(lambda m: f'{m.group(1)}"{address}"', text, count=1)
    if count != 1:
        raise ValueError(f"{CLIENT_CONFIG_TOML} has no serverAddress line")
    return new.encode("utf-8")


def set_server_address_json(data: bytes, address: str) -> bytes:
    """Return the JSON client config with serverAddress replaced."""
    obj = json.loads(data.decode("utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError(f"{CLIENT_CONFIG_JSON} must be a JSON object")
    obj["serverAddress"] = address
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def infer_java_version(mc_version: str) -> int:
    parts = [int(p) for p in re.findall(r"\d+", mc_version)[:3]]
    while len(parts) < 3:
        parts.append(0)
    return 21 if tuple(parts) >= (1, 20, 5) else 17


def detect_pack_from_curseforge(archive) -> dict | None:
    if "minecraftinstance.json" not in archive.namelist():
        return None
    meta = json.loads(archive.read("minecraftinstance.json").decode("utf-8-sig"))
    mc = str(meta.get("gameVersion") or "").strip()
    loader = meta.get("baseModLoader") or {}
    loader_name = str(loader.get("name") or "").lower()
    loader_ver = str(loader.get("forgeVersion") or "").strip()
    if not mc or not loader_ver:
        return None
    if loader_name.startswith("neoforge"):
        return {"formatVersion": 1, "components": [
            {"important": True, "uid": "net.minecraft", "version": mc},
            {"uid": "net.neoforged", "version": loader_ver},
        ]}
    if loader_name.startswith("forge"):
        return {"formatVersion": 1, "components": [
            {"important": True, "uid": "net.minecraft", "version": mc},
            {"uid": "net.minecraftforge", "version": loader_ver},
        ]}
    return None


def server_address(data: bytes) -> str:
    match = re.search(r'^\s*serverAddress\s*=\s*"([^"]*)"', data.decode("utf-8"), re.MULTILINE)
    return match.group(1) if match else ""


PRESERVED_NAMES = {
    "options.txt", "optionsof.txt", "servers.dat", "servers.dat_old",
    "usercache.json", "logs", "saves", "screenshots", "crash-reports",
    "xaero", "journeymap",
}


def managed_path(name: str, root: str | None = "minecraft") -> str | None:
    path = PurePosixPath(name)
    if path.is_absolute() or "\\" in name or ".." in path.parts:
        raise ValueError(f"Unsafe ZIP path: {name}")
    parts = path.parts
    if root is None:  # no wrapper folder: config/, mods/, ... sit at the top of the ZIP
        parts = ("",) + parts
        root = ""
    if len(parts) < 3 or parts[0] != root or parts[1] not in MANAGED_DIRS:
        return None
    # config/defaultoptions holds the initial options for new players, so its options.txt is published.
    if parts[1:3] != ("config", "defaultoptions") and any(part.lower() in PRESERVED_NAMES for part in parts[1:]):
        return None
    relative = "/".join(parts[1:])
    if relative.lower() in EXCLUDED_FILES:
        return None
    return relative


class DirArchive:
    """A folder presented with the small part of the zipfile.ZipFile API this script uses."""

    class Member:
        def __init__(self, filename: str, size: int):
            self.filename = filename
            self.file_size = size

        def is_dir(self) -> bool:
            return False

    def __init__(self, root: Path):
        self.root = root
        self._members = [self.Member(path.relative_to(root).as_posix(), path.stat().st_size)
                         for path in sorted(root.rglob("*")) if path.is_file()]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def namelist(self):
        return [m.filename for m in self._members]

    def infolist(self):
        return list(self._members)

    def open(self, member):
        return (self.root / member.filename).open("rb")

    def read(self, member) -> bytes:
        name = member if isinstance(member, str) else member.filename
        return (self.root / name).read_bytes()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip_path", type=Path, help="pack ZIP, or the pack folder itself")
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--base-url", required=True,
                        help="Public URL of the payload directory, e.g. http://host:8090/files/")
    parser.add_argument("--channel", choices=("release", "alpha"), default="release",
                        help="alpha writes manifest-alpha.json with \"channel\": \"alpha\"; release writes manifest.json")
    parser.add_argument("--alpha-server", default="alpha.raidzone.online",
                        help="serverAddress written into config/plomo-client.toml on the alpha channel")
    parser.add_argument("--release-server", default=RELEASE_SERVER,
                        help="serverAddress written into config/plomo-client.toml on the release channel")
    parser.add_argument("--only-dir", action="append", default=[],
                        help="publish only these top-level folders of the pack (repeatable), e.g. config mods resourcepacks")
    parser.add_argument("--exclude-dir", action="append", default=[],
                        help="top-level folder of the pack to leave out (repeatable), e.g. tacz")
    parser.add_argument("--materialize", action="store_true",
                        help="Extract managed files under output_dir/files for HTTP hosting")
    args = parser.parse_args()

    files = []
    seen = set()
    client_config_checked = False
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (DirArchive(args.zip_path) if args.zip_path.is_dir() else zipfile.ZipFile(args.zip_path)) as archive:
        names = archive.namelist()
        if "mmc-pack.json" in names:
            # Full Prism instance export: files live under minecraft/.
            root = "minecraft"
            pack = json.loads(archive.read("mmc-pack.json"))
            instance_cfg = archive.read("instance.cfg").decode("utf-8-sig", errors="replace")
            declared_version = next((line.split("=", 1)[1].strip() for line in instance_cfg.splitlines()
                                     if line.startswith("ManagedPackVersionName=")), None)
            if declared_version and declared_version != args.version:
                raise ValueError(f"Instance declares version {declared_version}, not {args.version}")
        else:
            # Plain folder ZIP: either config/, mods/, ... directly at the top, or inside one wrapper folder
            # (e.g. beta-0.34/config, beta-0.34/mods).
            roots = {name.split("/", 1)[0] for name in names}
            if roots & MANAGED_DIRS:
                root = None
            elif len(roots) == 1:
                root = roots.pop()
            else:
                raise ValueError(f"Expected the pack folders (config, mods, ...) or a single wrapper folder, found {sorted(roots)[:5]}")
            pack = detect_pack_from_curseforge(archive) or PACK_COMPONENTS
        components = {item["uid"]: item["version"] for item in pack["components"]}
        mc_version = components.get("net.minecraft")
        forge_version = components.get("net.minecraftforge")
        neoforge_version = components.get("net.neoforged")
        if not mc_version or (not forge_version and not neoforge_version):
            raise ValueError(f"Expected net.minecraft and either net.minecraftforge or net.neoforged, found {components}")
        java_version = infer_java_version(mc_version)
        # Without earlyWindowProvider = "PlomoEarlyLoading" in fml.toml Forge uses its own loading screen and the
        # plomo-early-loading mod does nothing: refuse a pack whose fml.toml does not enable it, warn if it is missing.
        fml = next((m for m in archive.infolist() if not m.is_dir() and managed_path(m.filename, root) == FML_CONFIG), None)
        if fml is None:
            print(f"WARNING: {FML_CONFIG} is not in the pack; players will not see the PLOMO loading screen.")
        elif not _EARLY_PROVIDER.search(archive.read(fml).decode("utf-8", errors="replace")):
            raise ValueError(f'{FML_CONFIG} does not set earlyWindowProvider = "PlomoEarlyLoading"')
        for member in archive.infolist():
            if member.is_dir():
                continue
            rel = managed_path(member.filename, root)
            if rel is None or rel.split("/", 1)[0] in args.exclude_dir:
                continue
            if args.only_dir and rel.split("/", 1)[0] not in args.only_dir:
                continue
            if rel.casefold() in seen:
                raise ValueError(f"Duplicate destination path: {rel}")
            seen.add(rel.casefold())
            digest = hashlib.sha256()
            target = args.output_dir / "files" / Path(*PurePosixPath(rel).parts)
            if rel in (CLIENT_CONFIG_TOML, CLIENT_CONFIG_JSON):
                # Force the right serverAddress for the channel so it is never forgotten:
                # alpha servers for alpha builds, the real server for releases.
                data = archive.read(member)
                target_server = args.alpha_server if args.channel == "alpha" else args.release_server
                if rel == CLIENT_CONFIG_JSON:
                    data = set_server_address_json(data, target_server)
                else:
                    data = set_server_address_toml(data, target_server)
                client_config_checked = True
                digest.update(data)
                if args.materialize:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                files.append({"path": rel, "size": len(data), "sha256": digest.hexdigest()})
                continue
            if args.materialize:
                target.parent.mkdir(parents=True, exist_ok=True)
                out = target.open("wb")
            else:
                out = None
            try:
                with archive.open(member) as source:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        if out is not None:
                            out.write(chunk)
            finally:
                if out is not None:
                    out.close()
            files.append({"path": rel, "size": member.file_size, "sha256": digest.hexdigest()})

    if args.channel == "alpha" and not client_config_checked:
        raise ValueError(f"Neither {CLIENT_CONFIG_JSON} nor {CLIENT_CONFIG_TOML} is in the pack; the alpha would connect to the real server")
    files.sort(key=lambda item: item["path"].casefold())
    manifest = {
        "schema": 1,
        "pack": "PLOMO",
        "version": args.version,
        "minecraft": mc_version,
        "java": java_version,
        "mmc_pack": pack,
        "base_url": args.base_url.rstrip("/") + "/",
        "files": files,
    }
    if forge_version:
        manifest["forge"] = forge_version
    if neoforge_version:
        manifest["neoforge"] = neoforge_version
    if args.channel == "alpha":
        manifest["channel"] = "alpha"  # the launcher shows "(alpha)" next to the installed version
    destination = args.output_dir / ("manifest-alpha.json" if args.channel == "alpha" else "manifest.json")
    destination.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    total = sum(item["size"] for item in files)
    print(f"{destination}: {len(files)} files, {total:,} bytes")
    if not args.materialize:
        print("Payload not extracted; run again with --materialize before publishing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
