"""Preview the next platform-specific patch releases. --write updates local files only."""
import argparse
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = "pureview-remote/version_info.py"
ANDROID = "android/app/build.gradle"


def git(*args):
    return subprocess.check_output(("git", *args), cwd=ROOT).decode("utf-8")


def changed(tag, android):
    # Only shipped code, assets and build inputs count. Include newly staged files.
    scope = (["android/app/src/main", "android/app/build.gradle", "android/build.gradle",
              "android/settings.gradle", "android/gradle.properties", "android/build-mesh.sh"] if android else
             ["pureview-remote", ":(exclude)pureview-remote/tests", ":(exclude)pureview-remote/screenshots",
              ":(exclude,glob)pureview-remote/*.md"])
    return bool(git("diff", "--name-only", "-z", tag, "--", *scope))


def next_version(source, android):
    pattern = r"(?m)^\s*versionName '([0-9.]+)'" if android else r'(?m)^VERSION = "([\d.]+)"'
    match = re.search(pattern, source)
    if not match:
        raise ValueError("Cannot identify the installed source version")
    old = match[1]
    major, minor, patch = map(int, old.split("."))
    new = f"{major}.{minor}.{patch + 1}"
    source = source[:match.start(1)] + new + source[match.end(1):]
    if android:
        source, count = re.subn(r"(?m)^(\s*versionCode\s+)([0-9]+)$",
                                lambda m: m[1] + str(int(m[2]) + 1), source)
        if count != 1:
            raise ValueError("Expected one Android versionCode")
    return old, new, source


def prepare():
    edits = {}
    for path in (WINDOWS, ANDROID):
        android = path == ANDROID
        source = (ROOT / path).read_text(encoding="utf-8")
        old, new, updated = next_version(source, android)
        tag = "v" + old
        if android and git("tag", "--list", "android-" + tag).strip():
            tag = "android-" + tag
        if not git("tag", "--list", tag).strip():
            raise ValueError(f"Missing {tag}. Fetch release tags or check for an already prepared version.")
        if changed(tag, android):
            edits[path] = (new, updated)
    for path, (version, _) in edits.items():
        combined = WINDOWS in edits and edits[WINDOWS][0] == version
        prefix = "android-v" if path == ANDROID and not combined else "v"
        tag = prefix + version
        if git("tag", "--list", tag).strip():
            raise ValueError(f"Release tag {tag} already exists")
        print(f"{'Android' if path == ANDROID else 'Windows'}: {tag}")
    return edits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Write just the changed platform versions")
    args = parser.parse_args()
    edits = prepare()
    if not edits:
        print("No client changes.")
    elif args.write:
        for name, (_, updated) in edits.items():
            (ROOT / name).write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    main()
