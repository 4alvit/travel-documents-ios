#!/usr/bin/env python3
"""Exercise the exact published RC payload: identity, checksums, install, launch.

This covers the mechanical half of the gate `docs/github-releases.md` describes —
that the downloaded artifact is the candidate that was published, that its bytes
match every record the release carries, and that the app installs and runs on a
Simulator. It does not replace the recorded batch-import and
authentication/privacy runs, whose xcresult still needs a person's review.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import time
import zipfile

REPOSITORY = "4alvit/travel-documents-ios"
BUNDLE = "com.4alvit.tripfolio"
EXECUTABLE = "Tripfolio"
SOURCE_PREFIX = "travel-documents-ios-"
REQUIRED_ASSETS = {"SHA256SUMS", "preview-build.json", "preview-provenance.json", "PREVIEW-README.txt"}
MANIFEST = "release-manifest.json"


def run(*arguments: str) -> str:
    return subprocess.check_output(arguments, text=True, stderr=subprocess.PIPE).strip()


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def commit(value: object) -> str:
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value), "Expected an immutable Git identity")
    return str(value)


def positive(value: object) -> int:
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value), "Expected a positive run identifier")
    return int(str(value))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download(tag: str, destination: Path) -> None:
    environment = dict(os.environ)
    environment.setdefault("GH_HOST", "github.com")
    subprocess.run(
        ["gh", "release", "download", tag, "--repo", REPOSITORY, "--dir", str(destination)],
        check=True, env=environment, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


def verify_release(tag: str, expected: dict, payload: Path) -> dict:
    release = json.loads(run("gh", "api", f"repos/{REPOSITORY}/releases/tags/{tag}"))
    require(int(release["id"]) == expected["release_id"], "Published release id differs from the accepted one")
    require(bool(release.get("prerelease")), "An RC must remain a prerelease")
    require(release.get("tag_name") == tag, "Published tag differs from the accepted one")
    manifest_path = payload / MANIFEST
    require(manifest_path.is_file(), "release-manifest.json is missing from the payload")
    require(sha256(manifest_path) == expected["manifest_sha256"], "Release manifest hash differs from the accepted one")
    manifest = json.loads(manifest_path.read_text())
    require(manifest.get("repository") == REPOSITORY, "Manifest belongs to another repository")
    require(manifest.get("tag") == tag, "Manifest tag differs")
    require(commit(manifest.get("source_sha")) == expected["source_sha"], "Manifest source commit differs")
    require(int(manifest.get("run_id")) == expected["run_id"], "Manifest producer run differs")
    require(int(manifest.get("run_attempt")) == expected["run_attempt"], "Manifest producer attempt differs")
    recorded = {str(asset["name"]): str(asset["sha256"]) for asset in manifest.get("assets", [])}
    require(set(recorded) >= REQUIRED_ASSETS, "Manifest asset inventory is incomplete")
    downloaded = {path.name for path in payload.iterdir() if path.is_file()}
    require(downloaded == set(recorded) | {MANIFEST}, "Downloaded payload differs from the manifest inventory")
    for name, digest in recorded.items():
        require(sha256(payload / name) == digest, f"Payload member does not match the manifest: {name}")
    sums = {}
    for line in (payload / "SHA256SUMS").read_text().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        require(match is not None, "Invalid checksum inventory line")
        sums[match.group(2)] = match.group(1)
    require(set(sums) <= set(recorded), "Checksum inventory names a member the release does not carry")
    for name, digest in sums.items():
        require(recorded[name] == digest, f"Checksum inventory disagrees with the manifest: {name}")
    return manifest


def simulator_app(payload: Path) -> Path:
    archives = sorted(payload.glob(f"{SOURCE_PREFIX}*-unsigned-simulator.zip"))
    require(len(archives) == 1, "Expected exactly one Simulator payload")
    extraction = payload / "app"
    with zipfile.ZipFile(archives[0]) as archive:
        for member in archive.infolist():
            require(not member.filename.startswith("/") and ".." not in Path(member.filename).parts, "Unsafe payload member")
        archive.extractall(extraction)
    app = extraction / f"{EXECUTABLE}.app"
    require(app.is_dir(), "Simulator app is missing from the payload")
    info = plistlib.loads((app / "Info.plist").read_bytes())
    require(info.get("CFBundleIdentifier") == BUNDLE, "Payload bundle identifier differs")
    require(info.get("CFBundleExecutable") == EXECUTABLE, "Payload executable differs")
    require(info.get("CFBundleSupportedPlatforms") == ["iPhoneSimulator"], "Payload is not a Simulator build")
    return app


def choose_device(family: str) -> str:
    devices = json.loads(run("xcrun", "simctl", "list", "devices", "available", "--json")).get("devices", {})
    prefix = "iPad" if family == "ipad" else "iPhone"
    for runtime in sorted(devices, reverse=True):
        for device in devices[runtime]:
            if str(device.get("name", "")).startswith(prefix) and device.get("isAvailable", True):
                return str(device["udid"])
    raise ValueError(f"No available {family} Simulator runtime is installed")


def exercise(app: Path, family: str, evidence: Path) -> dict:
    udid = choose_device(family)
    subprocess.run(["xcrun", "simctl", "boot", udid], check=False, text=True, stderr=subprocess.DEVNULL)
    subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True, text=True, stderr=subprocess.PIPE)
    subprocess.run(["xcrun", "simctl", "install", udid, str(app)], check=True, text=True, stderr=subprocess.PIPE)
    launch = json.loads(run("xcrun", "simctl", "launch", udid, BUNDLE, "--terminate-running-process"))
    time.sleep(10)
    screenshot = evidence / f"launch-{family}.png"
    subprocess.run(["xcrun", "simctl", "io", udid, "screenshot", str(screenshot)], check=True, text=True, stderr=subprocess.PIPE)
    require(screenshot.is_file() and screenshot.stat().st_size > 0, "Simulator screenshot was not captured")
    installed = run("xcrun", "simctl", "get_app_container", udid, BUNDLE, "app")
    subprocess.run(["xcrun", "simctl", "terminate", udid, BUNDLE], check=False, text=True, stderr=subprocess.DEVNULL)
    subprocess.run(["xcrun", "simctl", "shutdown", udid], check=False, text=True, stderr=subprocess.DEVNULL)
    return {
        "device_udid": udid,
        "device_family": family,
        "launch_process_id": launch.get("processIdentifier"),
        "installed_path_suffix": Path(installed).name,
        "screenshot": screenshot.name,
        "screenshot_sha256": sha256(screenshot),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected", required=True, type=Path)
    parser.add_argument("--harness-sha", required=True)
    parser.add_argument("--device", required=True, choices=("iphone", "ipad"))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    raw = json.loads(args.expected.read_text())
    expected = {
        "tag": str(raw["tag"]),
        "source_sha": commit(raw["source_sha"]),
        "run_id": positive(str(raw["run_id"])),
        "run_attempt": positive(str(raw["run_attempt"])),
        "release_id": positive(str(raw["release_id"])),
        "manifest_sha256": str(raw["manifest_sha256"]),
    }
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+-rc\.[1-9][0-9]*", expected["tag"]) is not None,
            "Acceptance is for an exact published RC tag")
    require(commit(args.harness_sha) == run("git", "rev-parse", "HEAD"), "Harness checkout differs from the reviewed commit")
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    payload = output / "payload"
    payload.mkdir(exist_ok=True)
    download(expected["tag"], payload)
    manifest = verify_release(expected["tag"], expected, payload)
    app = simulator_app(payload)
    exercised = exercise(app, args.device, output)
    receipt = {
        "schema": 1,
        "repository": REPOSITORY,
        "tag": expected["tag"],
        "release_id": expected["release_id"],
        "source_sha": expected["source_sha"],
        "candidate_run_id": expected["run_id"],
        "candidate_run_attempt": expected["run_attempt"],
        "manifest_sha256": expected["manifest_sha256"],
        "manifest_version": manifest.get("version"),
        "manifest_channel": manifest.get("channel"),
        "harness_sha": args.harness_sha,
        "exercised": exercised,
        "app_store_release": False,
        "boundaries": [
            "Installs and launches the exact downloaded Simulator payload; it is not a device build and grants no TestFlight access.",
            "The batch-import and authentication/privacy cases stay in release-qualification.yml and their xcresult is still reviewed by a person.",
        ],
    }
    (output / "acceptance.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(f"Accepted {expected['tag']} on {exercised['device_family']}: launch pid {exercised['launch_process_id']}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError, zipfile.BadZipFile,
            plistlib.InvalidFileException) as error:
        print(f"RC payload acceptance failed: {type(error).__name__}: {error}".strip(), file=sys.stderr)
        raise SystemExit(1) from None
