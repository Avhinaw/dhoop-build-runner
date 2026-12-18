#!/usr/bin/env python3
import argparse
import json
import re
from pathlib import Path


IMPORT_RE = re.compile(r"(?:from\s*|import\s*\(|require\s*\()(['\"])([^'\"]+)\1")
EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".json")
NODE_BUILTINS = {
    "assert", "buffer", "child_process", "crypto", "events", "fs", "http", "https",
    "module", "os", "path", "perf_hooks", "process", "stream", "string_decoder",
    "timers", "tty", "url", "util", "vm", "worker_threads", "zlib",
}


def package_name(specifier: str) -> str:
    parts = specifier.split("/")
    return "/".join(parts[:2]) if specifier.startswith("@") else parts[0]


def resolve_local(source: Path, specifier: str) -> bool:
    target = (source.parent / specifier).resolve()
    candidates = [target]
    if target.suffix == "":
        candidates.extend(target.with_suffix(ext) for ext in EXTENSIONS)
        candidates.extend(target / f"index{ext}" for ext in EXTENSIONS)
    return any(candidate.is_file() for candidate in candidates)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    args = parser.parse_args()

    manifest_path = args.project / "package.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    declared = set()
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        values = manifest.get(section, {})
        if isinstance(values, dict):
            declared.update(values)

    errors: list[str] = []
    source_files = sorted(
        path for path in args.project.rglob("*")
        if path.is_file() and path.suffix in {".js", ".jsx", ".ts", ".tsx"}
        and "node_modules" not in path.parts
    )
    for source in source_files:
        text = source.read_text(encoding="utf-8")
        for _, specifier in IMPORT_RE.findall(text):
            if specifier.startswith("."):
                if not resolve_local(source, specifier):
                    errors.append(f"{source.relative_to(args.project)} -> missing local module {specifier}")
                continue
            root = package_name(specifier)
            if root.startswith("node:") or root in NODE_BUILTINS:
                continue
            if root not in declared:
                errors.append(f"{source.relative_to(args.project)} -> undeclared package {root}")

    if errors:
        raise SystemExit("Editor source preflight failed:\n- " + "\n- ".join(errors))
    print(f"Editor source preflight passed ({len(source_files)} source files checked).")


if __name__ == "__main__":
    main()
