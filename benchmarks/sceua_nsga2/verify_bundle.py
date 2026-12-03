#!/usr/bin/env python3
"""Read-only content integrity check after transfer; no models, imports or installs."""
import hashlib
import json
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    manifest = json.loads((root / "package_manifest.json").read_text())
    errors = []
    for item in manifest["files"]:
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Unsafe bundle path")
        path = root / relative
        if not path.is_file() or root not in path.resolve().parents:
            errors.append(str(relative) + ": missing or external")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            errors.append(str(relative) + ": hash mismatch")
    print(json.dumps({"files_checked": len(manifest["files"]), "ok": not errors, "errors": errors}, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
