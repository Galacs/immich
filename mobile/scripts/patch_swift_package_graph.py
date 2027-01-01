#!/usr/bin/env python3
"""Drop SwiftPM packages that are only used by disabled traits/other platforms.

Xcode 26.2/26.3's IDESwiftPackageCore crashes while registering the package
graph for Immich v4:

    -[NSMutableArray insertObjects:atIndexes:]: count of array (36) differs
    from count of index set (34)

The graph contains two packages that are conditional and not used on iOS:
`swift-tagged` (SQLiteData/StructuredQueries traits) and `OpenCombine`
(CombineSchedulers trait for Linux). Removing those package dependencies from
the fetched manifests, and from Package.resolved, makes the graph match.

Run this after Xcode has fetched the packages (the first resolve is expected
to crash) and before the real build.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def find_checkouts() -> Path:
    direct = Path("mobile/build/ios/SourcePackages/checkouts")
    if direct.is_dir() and (direct / "sqlite-data").is_dir():
        return direct
    # The Flutter tool has used a couple of differently named build dirs.
    for candidate in Path("mobile/build").glob("**/SourcePackages/checkouts"):
        if (candidate / "sqlite-data").is_dir():
            return candidate
    raise SystemExit("Could not find mobile/build/**/SourcePackages/checkouts")


def remove(pattern: str, path: Path, label: str) -> None:
    text = path.read_text()
    updated, count = re.subn(pattern, "", text)
    if count:
        # Xcode writes its package checkouts read-only.
        path.chmod(0o644)
        path.write_text(updated)
        print(f"patched {path}: removed {count} {label}")
    else:
        print(f"already clean {path}: {label}")


def patch_manifest(path: Path, package_url: str, product_name: str, trait: str) -> None:
    if not path.is_file():
        raise SystemExit(f"missing package manifest: {path}")

    # The dependency line is unconditional in Package.swift even when the
    # corresponding trait is not enabled.
    package_pattern = (
        r'[ \t]*\.package\(url:\s*"' + re.escape(package_url) + r'"[^\n]*\),\n'
    )
    product_pattern = (
        r'[ \t]*\.product\(\s*'
        r'name:\s*"' + re.escape(product_name) + r'",\s*'
        r'package:\s*"' + re.escape(package_url.rsplit("/", 1)[-1].removesuffix(".git")) + r'",\s*'
        r'condition:\s*\.when\([^\n]*\["' + re.escape(trait) + r'"\]\)\s*'
        r'\),\n?'
    )

    remove(package_pattern, path, f"{package_url} dependency")
    remove(product_pattern, path, f"{product_name} product dependency")


def patch_locks() -> None:
    roots = [
        Path("mobile/ios/Runner.xcworkspace/xcshareddata/swiftpm/Package.resolved"),
        Path("mobile/ios/Runner.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"),
    ]
    dropped = {"swift-tagged", "opencombine"}
    for path in roots:
        if not path.is_file():
            raise SystemExit(f"missing Package.resolved: {path}")
        data = json.loads(path.read_text())
        pins = data.get("pins", [])
        filtered = [pin for pin in pins if pin.get("identity") not in dropped]
        if len(filtered) != len(pins):
            data["pins"] = filtered
            path.chmod(0o644)
            path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
            print(f"patched {path}: removed {len(pins) - len(filtered)} pins")
        else:
            print(f"already clean {path}: pins")


def main() -> int:
    checkouts = find_checkouts()
    print(f"Using Swift package checkouts at {checkouts}")

    patch_manifest(
        checkouts / "sqlite-data/Package.swift",
        "https://github.com/pointfreeco/swift-tagged",
        "Tagged",
        "SQLiteDataTagged",
    )
    patch_manifest(
        checkouts / "swift-structured-queries/Package.swift",
        "https://github.com/pointfreeco/swift-tagged",
        "Tagged",
        "Tagged",
    )
    patch_manifest(
        checkouts / "combine-schedulers/Package.swift",
        "https://github.com/OpenCombine/OpenCombine.git",
        "OpenCombineShim",
        "OpenCombineSchedulers",
    )

    patch_locks()

    # The package workspace state still describes the old graph. Rebuild it
    # from the patched manifests and lock files on the next xcodebuild.
    for state in Path("mobile/build").glob("**/SourcePackages/workspace-state.json"):
        state.unlink()
        print(f"removed stale {state}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
