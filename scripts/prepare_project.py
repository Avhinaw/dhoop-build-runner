#!/usr/bin/env python3
import argparse
import json
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree


MAX_ENTRIES = 20_000
MAX_UNCOMPRESSED_BYTES = 536_870_912
PRIVATE_BASENAMES = {".npmrc", ".yarnrc.yml", ".netrc", ".git-credentials"}
PRIVATE_SUFFIXES = (".jks", ".keystore", ".p12", ".pfx", ".pem", ".key")


def safe_archive_path(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    path = PurePosixPath(name)
    mode = info.external_attr >> 16
    trimmed_name = name[:-1] if name.endswith("/") else name
    parts = tuple(trimmed_name.split("/"))
    basename = path.name.lower()
    lowered_parts = {part.lower() for part in parts}
    if (
        not name
        or "\\" in name
        or "\0" in name
        or path.is_absolute()
        or re.match(r"^[A-Za-z]:", name)
        or any(part in ("", ".", "..") for part in parts)
        or stat.S_ISLNK(mode)
    ):
        raise ValueError(f"Unsafe archive path: {name!r}")
    if (
        lowered_parts.intersection({"node_modules", ".git"})
        or basename in PRIVATE_BASENAMES
        or re.search(r"(^|/)\.env(?:\.[^/]*)?$", name, re.IGNORECASE)
        or basename.endswith(PRIVATE_SUFFIXES)
    ):
        raise ValueError(f"Remove credentials or dependency files from the archive: {name!r}")
    return path


def extract_entry(
    archive: zipfile.ZipFile,
    entry: zipfile.ZipInfo,
    destination: Path,
    relative: PurePosixPath | None = None,
) -> None:
    relative = relative or safe_archive_path(entry)
    target = destination.joinpath(*relative.parts)
    if entry.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with archive.open(entry) as source, target.open("wb") as output:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if written > entry.file_size or written > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("A source archive entry exceeded its declared size")
            output.write(chunk)
    if written != entry.file_size:
        raise ValueError(f"Source archive entry has an invalid size: {entry.filename}")


def is_cli_project(root: str, names: set[str], archive: zipfile.ZipFile) -> bool:
    prefix = f"{root}/" if root else ""
    required = (
        prefix + "android/gradlew",
        prefix + "android/settings.gradle",
        prefix + "android/settings.gradle.kts",
        prefix + "android/app/build.gradle",
        prefix + "android/app/build.gradle.kts",
    )
    if required[0] not in names or not any(name in names for name in required[1:3]):
        return False
    if not any(name in names for name in required[3:5]):
        return False
    manifest_name = prefix + "package.json"
    try:
        manifest = json.loads(archive.read(manifest_name))
    except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(manifest, dict):
        return False
    dependencies = [manifest.get("dependencies"), manifest.get("devDependencies")]
    return any(isinstance(item, dict) and isinstance(item.get("react-native"), str) for item in dependencies)


def extract(args: argparse.Namespace) -> None:
    args.destination.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(args.archive) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_UNCOMPRESSED_BYTES:
            raise ValueError("The source archive exceeds its configured limits")
        seen: set[str] = set()
        names: set[str] = set()
        for entry in entries:
            relative = safe_archive_path(entry)
            normalized = relative.as_posix().rstrip("/").lower()
            if normalized in seen:
                raise ValueError("The source archive contains duplicate paths")
            seen.add(normalized)
            names.add(relative.as_posix().rstrip("/"))

        if args.mode == "editor":
            app_files = [entry for entry in entries if entry.filename == "App.tsx" and not entry.is_dir()]
            if len(app_files) != 1:
                raise ValueError("Editor source must contain exactly one root App.tsx")
            # Editor mode uses the generated App.tsx as the only project-owned
            # source file copied into the React Native scaffold. Preserve the
            # generated package manifest separately so the workflow can merge
            # its runtime dependencies into the scaffold before installing.
            extract_entry(archive, app_files[0], args.destination)
            package_files = [entry for entry in entries if entry.filename == "package.json" and not entry.is_dir()]
            if package_files:
                extract_entry(archive, package_files[0], args.destination)
            return

        candidates: set[str] = set()
        for name in names:
            if name == "package.json" or name.endswith("/package.json"):
                root = name[: -len("package.json")].rstrip("/")
                if is_cli_project(root, names, archive):
                    candidates.add(root)
        if len(candidates) != 1:
            raise ValueError("The archive must contain exactly one valid React Native CLI Android project")
        root = next(iter(candidates))
        for entry in entries:
            relative = safe_archive_path(entry)
            normalized = relative.as_posix().rstrip("/")
            if root and normalized != root and not normalized.startswith(root + "/"):
                continue
            if root and normalized == root:
                continue
            project_path = normalized[len(root) + 1 :] if root else normalized
            if not project_path:
                continue
            extract_entry(archive, entry, args.destination, PurePosixPath(project_path))


def configure(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[^<>:\"/\\|?*\x00-\x1f]{1,50}", args.app_name):
        raise ValueError("App name contains unsupported characters")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+", args.package_name):
        raise ValueError("Package name is invalid")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,29}", args.version_name):
        raise ValueError("Version name is invalid")
    if not 1 <= args.version_code <= 2_100_000_000:
        raise ValueError("Version code is invalid")

    android_app = args.project / "android" / "app"
    gradle_files = [android_app / "build.gradle", android_app / "build.gradle.kts"]
    gradle_file = next((candidate for candidate in gradle_files if candidate.is_file()), None)
    if not gradle_file:
        raise ValueError("The Android app Gradle file is missing")
    text = gradle_file.read_text(encoding="utf-8")
    text, app_count = re.subn(
        r'(?m)^(\s*applicationId\s*(?:=\s*)?)(["\'][^"\']*["\'])(.*)$',
        lambda match: f'{match.group(1)}"{args.package_name}"{match.group(3)}',
        text,
    )
    text, code_count = re.subn(
        r"(?m)^(\s*versionCode\s*(?:=\s*)?)\d+(\s*(?:#.*)?)$",
        lambda match: f"{match.group(1)}{args.version_code}{match.group(2)}",
        text,
    )
    text, name_count = re.subn(
        r'(?m)^(\s*versionName\s*(?:=\s*)?)(["\'][^"\']*["\'])(.*)$',
        lambda match: f'{match.group(1)}"{args.version_name}"{match.group(3)}',
        text,
    )
    if (app_count, code_count, name_count) != (1, 1, 1):
        raise ValueError("Expected one applicationId, versionCode and versionName in the Android app Gradle file")
    gradle_file.write_text(text, encoding="utf-8")

    strings_file = android_app / "src" / "main" / "res" / "values" / "strings.xml"
    if not strings_file.is_file():
        raise ValueError("Android app strings.xml is missing")
    xml = ElementTree.parse(strings_file)
    app_name = xml.find(".//string[@name='app_name']")
    if app_name is None:
        raise ValueError("Android app strings.xml has no app_name entry")
    app_name.text = args.app_name
    xml.write(strings_file, encoding="utf-8", xml_declaration=True)

    manifest_file = android_app / "src" / "main" / "AndroidManifest.xml"
    if not manifest_file.is_file():
        raise ValueError("Android app manifest is missing")
    android_namespace = "http://schemas.android.com/apk/res/android"
    ElementTree.register_namespace("android", android_namespace)
    manifest_xml = ElementTree.parse(manifest_file)
    application = manifest_xml.find(".//application")
    if application is None:
        raise ValueError("Android app manifest has no application entry")
    application.set(f"{{{android_namespace}}}label", "@string/app_name")
    manifest_xml.write(manifest_file, encoding="utf-8", xml_declaration=True)

    package_manifest = args.project / "package.json"
    manifest = json.loads(package_manifest.read_text(encoding="utf-8"))
    if isinstance(manifest, dict):
        manifest["name"] = "dhoopapp"
        package_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    extract_parser = subparsers.add_parser("extract")
    extract_parser.add_argument("--archive", type=Path, required=True)
    extract_parser.add_argument("--destination", type=Path, required=True)
    extract_parser.add_argument("--mode", choices=("upload", "editor"), required=True)
    configure_parser = subparsers.add_parser("configure")
    configure_parser.add_argument("--project", type=Path, required=True)
    configure_parser.add_argument("--app-name", required=True)
    configure_parser.add_argument("--package-name", required=True)
    configure_parser.add_argument("--version-name", required=True)
    configure_parser.add_argument("--version-code", type=int, required=True)
    args = parser.parse_args()
    if args.command == "extract":
        extract(args)
    else:
        configure(args)


if __name__ == "__main__":
    main()
