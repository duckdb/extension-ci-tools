#!/usr/bin/env python3
"""Run command-based phases of the extension distribution workflow.

GitHub actions that need ``uses:`` remain in the workflow.  Everything else is
kept here so optional operations do not each become a top-level Actions step.
"""

from __future__ import annotations

import argparse
import ast
import glob
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from typing import Callable, Mapping, Sequence
import urllib.error
import urllib.request


TRUE_VALUES = {"1", "true", "yes", "on"}
DEFAULT_DUCKDB_REPOSITORY = "https://github.com/duckdb/duckdb.git"
DEFAULT_PREBUILT_DUCKDB_BASE_URL = "https://duckdb-staging.duckdb.org"
# run_extension_autoload_tests.py's default test flags, for a helper whose TEST_FLAGS cannot be read
DEFAULT_BUNDLE_TEST_FLAGS = "--autoloading available --skip-compiled"
PREBUILT_DUCKDB_ARTIFACTS = {
    "linux_amd64": "duckdb-static-libs-linux-amd64.tar.gz",
    "linux_arm64": "duckdb-static-libs-linux-arm64.tar.gz",
    "linux_amd64_musl": "duckdb-static-libs-linux-amd64-musl.tar.gz",
    "linux_arm64_musl": "duckdb-static-libs-linux-arm64-musl.tar.gz",
    "osx_amd64": "duckdb-static-libs-osx-amd64.tar.gz",
    "osx_arm64": "duckdb-static-libs-osx-arm64.tar.gz",
    "windows_amd64": "duckdb-static-libs-windows-amd64.tar.gz",
    "windows_arm64": "duckdb-static-libs-windows-arm64.tar.gz",
    "windows_amd64_mingw": "duckdb-static-libs-windows-amd64-mingw.tar.gz",
}
PREBUILT_DUCKDB_USER_AGENT = "duckdb-extension-ci-tools/prebuilt-duckdb"
STAGED_DUCKDB_VERSION_PATTERN = re.compile(
    r"^v([0-9]+)\.([0-9]+)\.([0-9]+)(?:-(alpha|rc|dev)([0-9]+))?$"
)
DUCKDB_VERSION_STAGE_RANK = {"dev": 0, "alpha": 1, "rc": 2, None: 3}
SIRIUS_CUDA_EXTENSION_PATTERN = re.compile(r"sirius_cuda[0-9]+")
SIRIUS_CUDA_VCPKG_OVERRIDES_JQ = (
    '.overrides = (((.overrides // []) | '
    'map(select(.name != "openssl" and .name != "dlpack" and .name != "flatbuffers"))) + '
    '[{"name": "dlpack", "version": "0.8"}, '
    '{"name": "flatbuffers", "version": "24.3.25"}])'
)

# Intel Homebrew is deprecated; keep this installer pin only while osx_amd64 is
# supported. See https://github.com/Homebrew/brew/blob/main/docs/Support-Tiers.md#future-macos-support
INTEL_HOMEBREW_INSTALLER = (
    "https://raw.githubusercontent.com/Homebrew/install/"
    "0f5b7666a65fc2d1a2615549f02771353c250f9a/install.sh"
)


def format_command(command: Sequence[str] | str) -> str:
    return command if isinstance(command, str) else shlex.join(command)


def format_windows_command(command: Sequence[str]) -> str:
    """Serialize an argument list for execution by cmd.exe on Windows."""
    return subprocess.list2cmdline(command)


def is_true(value: str | None) -> bool:
    return (value or "").lower() in TRUE_VALUES


def tool_enabled(toolchains: str, tool: str) -> bool:
    return f";{tool};" in f";{toolchains.strip(';')};"


def prebuilt_duckdb_artifact_name(architecture: str) -> str:
    return PREBUILT_DUCKDB_ARTIFACTS.get(architecture, "")


def duckdb_cli_artifact_name(architecture: str) -> str:
    return prebuilt_duckdb_artifact_name(architecture).replace(
        "duckdb-static-libs-", "duckdb-cli-", 1
    )


def duckdb_test_artifact_name(architecture: str) -> str:
    return prebuilt_duckdb_artifact_name(architecture).replace(
        "duckdb-static-libs-", "duckdb-test-", 1
    )


def derive_duckdb_test_artifacts(matrices: Mapping[str, str]) -> dict[str, str]:
    return {
        entry["duckdb_arch"]: entry["prebuilt_duckdb_artifact"].replace(
            "duckdb-static-libs-", "duckdb-test-", 1
        )
        for name, matrix in matrices.items()
        if name.startswith("build_") and matrix
        for entry in json.loads(matrix)["include"]
        if entry.get("prebuilt_duckdb_artifact")
    }


def open_prebuilt_url(url: str):
    request = urllib.request.Request(
        url, headers={"User-Agent": PREBUILT_DUCKDB_USER_AGENT}
    )
    return urllib.request.urlopen(request, timeout=60)


def staged_duckdb_version(
    duckdb_commit: str,
    base_url: str = DEFAULT_PREBUILT_DUCKDB_BASE_URL,
    open_url=None,
) -> str:
    if re.fullmatch(r"[a-f0-9]{10,64}", duckdb_commit) is None:
        raise ValueError(f"invalid DuckDB commit: {duckdb_commit}")

    open_url = open_url or open_prebuilt_url
    version_url = (
        f"{base_url.rstrip('/')}/{duckdb_commit[:10]}/latest_alpha_version.txt"
    )
    with open_url(version_url) as response:
        version = response.read().decode("utf-8").strip()
    if STAGED_DUCKDB_VERSION_PATTERN.fullmatch(version) is None:
        raise ValueError(
            f"invalid staged DuckDB version for {duckdb_commit}: {version!r}"
        )
    return version


def tags_at_commit(remote_tags: str, duckdb_commit: str) -> list[str]:
    tags: set[str] = set()
    for line in remote_tags.splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) != 2 or fields[0] != duckdb_commit:
            continue
        ref = fields[1]
        if not ref.startswith("refs/tags/"):
            continue
        tag = ref.removeprefix("refs/tags/").removesuffix("^{}")
        tags.add(tag)
    return sorted(tags)


def fetch_duckdb_tags(
    duckdb_repository: str,
    duckdb_commit: str,
) -> list[str]:
    repository = duckdb_repository or DEFAULT_DUCKDB_REPOSITORY
    if "://" not in repository and not repository.startswith("git@"):
        repository = f"https://github.com/{repository.removesuffix('.git')}.git"
    remote_tags = subprocess.run(
        ["git", "ls-remote", "--tags", repository],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    return tags_at_commit(remote_tags, duckdb_commit)


def resolve_duckdb_version(
    duckdb_version: str,
    duckdb_commit: str,
    duckdb_tags: Sequence[str] = (),
    base_url: str = DEFAULT_PREBUILT_DUCKDB_BASE_URL,
    open_url=None,
) -> str:
    if duckdb_version:
        return duckdb_version

    fallback = duckdb_commit
    version_tag = highest_duckdb_version_tag(duckdb_tags)
    if version_tag:
        print(f"Selected DuckDB version tag: {version_tag}", flush=True)
        return version_tag
    if re.fullmatch(r"[a-f0-9]{10,64}", duckdb_commit) is None:
        return fallback

    open_url = open_url or open_prebuilt_url
    try:
        return staged_duckdb_version(duckdb_commit, base_url, open_url)
    except (OSError, urllib.error.URLError) as error:
        print(
            f"Could not resolve staged DuckDB version for {duckdb_commit}; "
            f"using {fallback}: {error}",
            flush=True,
        )
        return fallback


def duckdb_build_version(duckdb_version: str) -> str:
    if STAGED_DUCKDB_VERSION_PATTERN.fullmatch(duckdb_version) is None:
        return ""
    return duckdb_version


def duckdb_release_line(duckdb_version: str) -> str:
    match = STAGED_DUCKDB_VERSION_PATTERN.fullmatch(duckdb_version)
    if match is None:
        return "unversioned"
    major, minor, _, _, _ = match.groups()
    return f"{major}.{minor}"


def highest_duckdb_version_tag(tags: Sequence[str]) -> str:
    versions: list[tuple[tuple[int, int, int, int, int], str]] = []
    for tag in tags:
        match = STAGED_DUCKDB_VERSION_PATTERN.fullmatch(tag)
        if match is None:
            continue
        major, minor, patch, stage, stage_number = match.groups()
        versions.append(
            (
                (
                    int(major),
                    int(minor),
                    int(patch),
                    DUCKDB_VERSION_STAGE_RANK[stage],
                    int(stage_number or 0),
                ),
                tag,
            )
        )
    if not versions:
        return ""
    return max(versions)[1]


def test_environment(config: str) -> dict[str, str]:
    parsed = json.loads(config or "{}")
    values = parsed.get("test_env_variables", {})
    if not isinstance(values, dict):
        raise ValueError("test_env_variables must be a JSON object")
    def stringify(value: object) -> str:
        if isinstance(value, bool):
            return str(value).lower()
        if value is None:
            return "null"
        return str(value)

    return {str(key): stringify(value) for key, value in values.items()}


def extra_dependencies(config: str, architecture: str) -> list[str]:
    if not config:
        return []
    parsed = json.loads(config)
    values = parsed.get(architecture, [])
    if not isinstance(values, list):
        raise ValueError(f"vcpkg dependencies for {architecture} must be a list")
    return [str(value) for value in values]


class PhaseRunner:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self.env = dict(os.environ if environ is None else environ)
        self.platform = self.required("CI_PLATFORM")
        self.architecture = self.required("DUCKDB_PLATFORM")
        self.repository_root = Path(self.env.get("GITHUB_WORKSPACE", ".")).resolve()
        build_directory = Path(self.value("CI_BUILD_DIRECTORY", "."))
        if build_directory.is_absolute():
            raise ValueError("CI_BUILD_DIRECTORY must be relative to GITHUB_WORKSPACE")
        self.workspace = (self.repository_root / build_directory).resolve()
        try:
            self.workspace.relative_to(self.repository_root)
        except ValueError as error:
            raise ValueError(
                "CI_BUILD_DIRECTORY must stay within GITHUB_WORKSPACE"
            ) from error
        if not self.workspace.is_dir():
            raise ValueError(
                f"CI_BUILD_DIRECTORY does not exist: {build_directory}"
            )

    def value(self, name: str, default: str = "") -> str:
        return self.env.get(name, default)

    def duckdb_ref(self) -> str:
        return self.value("DUCKDB_COMMIT") or self.value("DUCKDB_VERSION")

    def required(self, name: str) -> str:
        value = self.value(name)
        if not value:
            raise ValueError(f"missing required environment variable: {name}")
        return value

    def enabled(self, name: str) -> bool:
        return is_true(self.value(name))

    def subprocess_environment(
        self, extra_env: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        environment = self.env.copy()
        if extra_env:
            environment.update(extra_env)
        if not duckdb_build_version(environment.get("DUCKDB_VERSION", "")):
            environment.pop("DUCKDB_VERSION", None)
        return environment

    def run(
        self,
        command: Sequence[str] | str,
        *,
        extra_env: Mapping[str, str] | None = None,
        shell: bool = False,
        cwd: Path | None = None,
    ) -> None:
        environment = self.subprocess_environment(extra_env)
        print(f"+ {format_command(command)}", flush=True)
        options = {
            "check": True,
            "cwd": cwd or self.workspace,
            "env": environment,
            "shell": shell,
        }
        if shell and os.name != "nt":
            options["executable"] = shutil.which("bash") or "/bin/bash"
        subprocess.run(command, **options)

    def capture(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
    ) -> str:
        print(f"+ {format_command(command)}", flush=True)
        completed = subprocess.run(
            command,
            check=True,
            cwd=cwd or self.workspace,
            env=self.subprocess_environment(),
            stdout=subprocess.PIPE,
            text=True,
        )
        return completed.stdout.strip()

    def append_github_file(self, variable: str, name: str, value: str) -> None:
        destination = self.value(variable)
        if not destination:
            return
        with open(destination, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")

    def set_environment(self, name: str, value: str) -> None:
        self.env[name] = value
        self.append_github_file("GITHUB_ENV", name, value)

    def add_path(self, value: Path) -> None:
        self.env["PATH"] = f"{value}{os.pathsep}{self.env.get('PATH', '')}"
        destination = self.value("GITHUB_PATH")
        if destination:
            with open(destination, "a", encoding="utf-8") as handle:
                handle.write(f"{value}\n")

    def retry_prefix(self) -> list[str]:
        retry_script = self.workspace / "duckdb" / "scripts" / "ci" / "retry.py"
        return [sys.executable, str(retry_script), "--"] if retry_script.is_file() else []

    def run_with_retry(
        self, command: Sequence[str], *, extra_env: Mapping[str, str] | None = None
    ) -> None:
        self.run([*self.retry_prefix(), *command], extra_env=extra_env)

    def brew_install(self, packages: Sequence[str], *, brew: Sequence[str] = ("brew",)) -> None:
        # Runner images ship Homebrew with auto-update disabled; an outdated brew can fail to pour
        # newly published bottles, so update it and retry once.
        try:
            self.run([*brew, "install", *packages])
        except subprocess.CalledProcessError:
            print("brew install failed; updating Homebrew and retrying", flush=True)
            self.run([*brew, "update"])
            self.run([*brew, "install", *packages])

    def checkout(self) -> None:
        duckdb_repository = self.value("CI_DUCKDB_GIT_REPOSITORY")
        duckdb_ref = self.duckdb_ref()
        duckdb_directory = self.workspace / "duckdb"
        if not duckdb_directory.is_dir():
            self.run(
                [
                    "git",
                    "clone",
                    duckdb_repository or "https://github.com/duckdb/duckdb.git",
                    "duckdb",
                ]
            )
        elif duckdb_repository:
            self.run(
                ["git", "-C", "duckdb", "remote", "set-url", "origin", duckdb_repository]
            )
        if duckdb_ref:
            self.run(["git", "-C", "duckdb", "fetch", "origin", duckdb_ref])
            self.run(["git", "-C", "duckdb", "checkout", duckdb_ref])

        duckdb_version = self.value("DUCKDB_VERSION")
        if not duckdb_version:
            self.run(["git", "-C", "duckdb", "fetch", "origin", "--tags", "--force"])
            tags = sorted(
                filter(
                    None,
                    self.capture(
                        ["git", "-C", "duckdb", "tag", "--points-at", "HEAD"]
                    ).splitlines(),
                )
            )
            print(
                "DuckDB tags pointing at HEAD: "
                + (", ".join(tags) if tags else "(none)"),
                flush=True,
            )
            duckdb_version = highest_duckdb_version_tag(tags)
            if duckdb_version:
                print(
                    f"Selected DuckDB version tag: {duckdb_version}",
                    flush=True,
                )
            else:
                duckdb_version = self.capture(
                    ["git", "-C", "duckdb", "rev-parse", "HEAD"]
                )
                print(
                    f"No supported DuckDB version tag found; using commit: {duckdb_version}",
                    flush=True,
                )
            if not duckdb_version:
                raise ValueError("could not resolve the DuckDB checkout version")
        self.set_environment("DUCKDB_VERSION", duckdb_version)
        self.append_github_file("GITHUB_OUTPUT", "duckdb_version", duckdb_version)

        extension_tag = self.value("CI_EXTENSION_TAG")
        if extension_tag:
            self.run(["git", "tag", extension_tag])

        duckdb_tag = self.value("DUCKDB_TAG")
        if duckdb_tag:
            self.run(["make", "set_duckdb_tag"], extra_env={"DUCKDB_TAG": duckdb_tag})

        if self.enabled("CI_FETCH_PREBUILT_DUCKDB"):
            self.prebuilt()

    def _open_prebuilt_url(self, url: str):
        return open_prebuilt_url(url)

    def download_staged_archive(self, url: str, destination: Path) -> None:
        temporary = destination.with_name(f".{destination.name}.part")
        legacy_name = ""
        if self.architecture == "windows_amd64_mingw":
            canonical_names = {
                prebuilt_duckdb_artifact_name(self.architecture),
                duckdb_cli_artifact_name(self.architecture),
                duckdb_test_artifact_name(self.architecture),
            }
            if destination.name in canonical_names:
                legacy_name = destination.name.replace(
                    "windows-amd64-mingw", "windows-mingw"
                )
        try:
            try:
                response = self._open_prebuilt_url(url)
            except urllib.error.HTTPError as error:
                if error.code != 404 or not legacy_name:
                    raise
                error.close()
                url = url.rsplit("/", 1)[0] + "/" + legacy_name
                print(f"Trying legacy MinGW archive: {url}", flush=True)
                response = self._open_prebuilt_url(url)
            with response, temporary.open("wb") as target:
                shutil.copyfileobj(response, target)
            temporary.replace(destination)
        except (OSError, urllib.error.URLError):
            temporary.unlink(missing_ok=True)
            raise

    def prebuilt_artifact(self) -> None:
        self.set_environment(
            "CI_PREBUILT_DUCKDB_ARTIFACT",
            self.value("CI_PREBUILT_DUCKDB_ARTIFACT")
            or prebuilt_duckdb_artifact_name(self.architecture),
        )

    def cli_artifact(self) -> None:
        artifact_name = duckdb_cli_artifact_name(self.architecture)
        if not artifact_name:
            raise ValueError(f"no DuckDB CLI artifact defined for {self.architecture}")
        self.set_environment("CI_DUCKDB_CLI_ARTIFACT", artifact_name)
        self.set_environment(
            "CI_DUCKDB_CLI_PATH",
            str(self.workspace / ".ci" / "duckdb-cli" / self.architecture),
        )

    def _prebuilt_cache_miss(self, url: str, error: Exception) -> None:
        print(
            f"Prebuilt DuckDB archive is unavailable; building DuckDB from source "
            f"instead ({url}: {error}).",
            flush=True,
        )

    def prebuilt(self) -> bool:
        if self.value("CI_BUILD_TYPE", "release").lower() != "release":
            print(
                "Prebuilt DuckDB archives are only available for release builds; "
                "building DuckDB from source.",
                flush=True,
            )
            return False

        artifact_name = self.value(
            "CI_PREBUILT_DUCKDB_ARTIFACT"
        ) or prebuilt_duckdb_artifact_name(self.architecture)
        if not artifact_name:
            print(
                f"No prebuilt DuckDB archive is defined for {self.architecture}; "
                "building DuckDB from source.",
                flush=True,
            )
            return False

        duckdb_commit = self.capture(
            ["git", "-C", "duckdb", "rev-parse", "HEAD"]
        ).lower()
        if re.fullmatch(r"[a-f0-9]{10,64}", duckdb_commit) is None:
            raise ValueError(f"invalid checked-out DuckDB commit: {duckdb_commit}")

        short_commit = duckdb_commit[:10]
        base_url = self.value(
            "CI_PREBUILT_DUCKDB_BASE_URL", DEFAULT_PREBUILT_DUCKDB_BASE_URL
        ).rstrip("/")
        staged_version = self.value("DUCKDB_VERSION")
        if STAGED_DUCKDB_VERSION_PATTERN.fullmatch(staged_version) is None:
            try:
                staged_version = staged_duckdb_version(
                    duckdb_commit, base_url, self._open_prebuilt_url
                )
            except (OSError, urllib.error.URLError) as error:
                version_url = f"{base_url}/{short_commit}/latest_alpha_version.txt"
                self._prebuilt_cache_miss(version_url, error)
                return False

        artifact_url = (
            f"{base_url}/{short_commit}/{staged_version}/duckdb/duckdb/"
            f"github_release/{artifact_name}"
        )
        default_artifact_root = (
            self.workspace / ".ci" / "prebuilt-duckdb" / self.architecture
        )
        artifact_root = Path(
            self.value("CI_PREBUILT_DUCKDB_PATH", str(default_artifact_root))
        )
        artifact_root.mkdir(parents=True, exist_ok=True)
        destination = artifact_root / artifact_name
        try:
            self.download_staged_archive(artifact_url, destination)
        except (OSError, urllib.error.URLError) as error:
            self._prebuilt_cache_miss(artifact_url, error)
            return False

        print(f"Using prebuilt DuckDB archive: {artifact_url}", flush=True)
        self.set_environment("CI_PREBUILT_DUCKDB_ARTIFACT", artifact_name)
        self.set_environment("CI_PREBUILT_DUCKDB_PATH", str(artifact_root.resolve()))
        return True

    def extension_config(self) -> str:
        config_parts: list[str] = []
        raw_paths = self.value("CI_EXTENSION_CONFIG_PATHS", "[]")
        paths = json.loads(raw_paths)
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ValueError("CI_EXTENSION_CONFIG_PATHS must be a JSON string array")
        for configured_path in paths:
            path = Path(configured_path)
            if not path.is_absolute():
                path = self.workspace / path
            if not path.is_file():
                raise FileNotFoundError(f"extension config does not exist: {path}")
            config_parts.append(path.read_text(encoding="utf-8").rstrip("\n"))
        inline_config = self.value("CI_EXTRA_EXTENSION_CONFIG")
        if inline_config:
            config_parts.append(inline_config.rstrip("\n"))
        return "\n\n".join(part for part in config_parts if part)

    def source_extensions(self) -> set[str]:
        """Extensions the config builds from a local checkout; a prebuilt copy would silently replace them."""
        parts = [self.extension_config()]
        # the Makefile always includes the repo's own config, whatever the matrix lists
        root_config = self.workspace / "extension_config.cmake"
        if root_config.is_file():
            parts.append(root_config.read_text(encoding="utf-8"))
        config = re.sub(r"#[^\n]*", "", "\n".join(parts))
        return {
            name.lower()
            for name in re.findall(
                r"(?i:duckdb_extension_load)\s*\(\s*(\w+)[^)]*\bSOURCE_DIR\b", config
            )
        }

    def inject_extension_config(self) -> None:
        config = self.extension_config()
        if not config:
            return
        path = self.workspace / "extension_config.cmake"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n# Injected Extension Config\n{config}\n")
        print(path.read_text(encoding="utf-8"))

    def install_vcpkg(self, installation: Path | None = None) -> None:
        if installation is None:
            installation = self.workspace / "local_vcpkg_installation"
        elif installation.exists():
            # a rerun outside CI: start from a fresh checkout
            shutil.rmtree(installation)
        installation.mkdir(parents=True)
        self.run(["cmake", "--version"])
        self.run(["git", "init"], cwd=installation)
        self.run(
            ["git", "remote", "add", "origin", self.required("CI_VCPKG_URL")],
            cwd=installation,
        )
        commit = self.required("CI_VCPKG_COMMIT")
        self.run(["git", "fetch", "origin", commit], cwd=installation)
        self.run(["git", "checkout", commit], cwd=installation)
        bootstrap = "bootstrap-vcpkg.bat" if self.platform == "windows" else "bootstrap-vcpkg.sh"
        self.run([str(installation / bootstrap)], cwd=installation)
        self.set_environment("VCPKG_ROOT", str(installation))
        self.set_environment(
            "VCPKG_TOOLCHAIN_PATH", str(installation / "scripts/buildsystems/vcpkg.cmake")
        )
        self.add_path(installation)

    def install_extra_vcpkg_dependencies(self, *, docker: bool = False) -> None:
        dependencies = extra_dependencies(
            self.value("CI_VCPKG_EXTRA_DEPENDENCIES"), self.architecture
        )
        for dependency in dependencies:
            if docker:
                self.run(
                    [
                        *self.docker_arguments(),
                        "vcpkg",
                        "install",
                        dependency,
                        "--recurse",
                    ]
                )
            else:
                self.run(["vcpkg", "install", dependency, "--recurse"])

    def setup_linux(self) -> None:
        if self.enabled("CI_LINUX_NATIVE_CONTAINER"):
            self.run_with_retry(
                ["make", "configure_ci"],
                extra_env=self.build_environment(),
            )
            return
        if self.enabled("CI_USE_DEFAULT_RUNNERS"):
            if self.enabled("CI_RUN_DISK_CLEAN_STEP"):
                images = subprocess.run(
                    ["docker", "images", "-a", "-q"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.split()
                if images:
                    try:
                        self.run(["docker", "rmi", *images])
                    except subprocess.CalledProcessError as error:
                        print(f"Warning: could not remove preinstalled Docker images: {error}")
            self.run(["sudo", "systemctl", "stop", "docker"])
            self.run(["sudo", "mkdir", "-p", "/mnt/docker-data"])
            self.run(
                "echo '{ \"data-root\": \"/mnt/docker-data\" }' | sudo tee /etc/docker/daemon.json",
                shell=True,
            )
            self.run(["sudo", "systemctl", "start", "docker"])
            self.run("docker info | grep 'Docker Root Dir'", shell=True)

        self.run_with_retry(
            ["make", "configure_ci"],
            extra_env={
                "DUCKDB_GIT_VERSION": self.duckdb_ref(),
                "LINUX_CI_IN_DOCKER": "0",
            },
        )

    def setup_macos(self) -> None:
        self.brew_install(["ninja", "autoconf", "make", "libtool", "automake", "autoconf-archive"])
        self.install_vcpkg()
        tools = self.value("CI_EXTRA_TOOLCHAINS")
        osx_arch = self.value("CI_OSX_BUILD_ARCH")
        if tool_enabled(tools, "rust") and osx_arch == "x86_64":
            self.run(["rustup", "target", "add", "x86_64-apple-darwin"])
        if tool_enabled(tools, "fortran"):
            self.brew_install(["gcc"])
        if tool_enabled(tools, "parser_tools"):
            self.brew_install(["bison", "flex"])
        if tool_enabled(tools, "omp"):
            self.setup_macos_omp()
        if tool_enabled(tools, "unixodbc"):
            self.setup_macos_unixodbc()
        if tool_enabled(tools, "downgraded_aws_cli"):
            self.run(["curl", "https://awscli.amazonaws.com/AWSCLIV2-2.22.35.pkg", "-o", "AWSCLIV2.pkg"])
            self.run(["sudo", "installer", "-pkg", "AWSCLIV2.pkg", "-target", "/"])
            self.run(["aws", "--version"])
        self.run(["make", "configure_ci"], extra_env={"DUCKDB_GIT_VERSION": self.duckdb_ref()})
        self.install_extra_vcpkg_dependencies()

    def setup_macos_omp(self) -> None:
        if self.architecture == "osx_amd64":
            self.run(
                f'arch -x86_64 /bin/bash -c "$(curl -fsSL {INTEL_HOMEBREW_INSTALLER})"',
                shell=True,
            )
            self.brew_install(["libomp"], brew=["arch", "-x86_64", "/usr/local/bin/brew"])
            prefix = "/usr/local/opt/libomp"
        else:
            self.brew_install(["libomp"])
            prefix = "/opt/homebrew/opt/libomp"
        self.set_environment("LDFLAGS", f"-L{prefix}/lib")
        self.set_environment("CFLAGS", f"-I{prefix}/include")
        self.set_environment("CPPFLAGS", f"-I{prefix}/include")
        self.set_environment("CXXFLAGS", f"-I{prefix}/include")

    def setup_macos_unixodbc(self) -> None:
        if self.architecture == "osx_amd64":
            self.run(
                f'arch -x86_64 /bin/bash -c "$(curl -fsSL {INTEL_HOMEBREW_INSTALLER})"',
                shell=True,
            )
            brew = "/usr/local/bin/brew"
        else:
            brew = "brew"
        self.run([brew, "config"])
        self.brew_install(["unixodbc"], brew=[brew])
        self.run([brew, "ls", "-v", "unixodbc"])

    def setup_windows(self) -> None:
        tools = self.value("CI_EXTRA_TOOLCHAINS")
        if tool_enabled(tools, "downgraded_aws_cli"):
            command = (
                "$app = Get-WmiObject -Class Win32_Product -Filter \"Name LIKE 'AWS Command Line Interface%'\"; "
                "if ($app) { $app.Uninstall() }; "
                "Start-Process msiexec.exe -ArgumentList '/i https://awscli.amazonaws.com/AWSCLIV2-2.22.35.msi /qn' -Wait"
            )
            self.run(["powershell", "-NoProfile", "-Command", command])
        self.run(["aws", "--version"])
        if tool_enabled(tools, "parser_tools"):
            self.run(["choco", "install", "winflexbison3", "-y"])
        self.run(["choco", "install", "ninja", "-y"])
        self.run(["choco", "install", "jq", "-y"])

        if self.architecture in {"windows_amd64_rtools", "windows_amd64_mingw"}:
            root = Path("C:/rtools42/x86_64-w64-mingw32.static.posix/bin")
            for source, destination in (
                ("gcc.exe", "x86_64-w64-mingw32-gcc.exe"),
                ("g++.exe", "x86_64-w64-mingw32-g++.exe"),
                ("gfortran.exe", "x86_64-w64-mingw32-gfortran.exe"),
            ):
                shutil.copy2(root / source, root / destination)
            zstd = Path("C:/rtools42/usr/bin/zstd.exe")
            if zstd.exists():
                zstd.rename(zstd.with_name("zstd-rtools.exe"))

        self.run(["make", "configure_ci"], extra_env=self.build_environment())
        self.install_extra_vcpkg_dependencies()

    def setup_wasm(self) -> None:
        self.install_vcpkg()
        if tool_enabled(self.value("CI_EXTRA_TOOLCHAINS"), "downgraded_aws_cli"):
            self.run(["curl", "https://awscli.amazonaws.com/awscli-exe-linux-x86_64-2.22.35.zip", "-o", "awscliv2.zip"])
            self.run(["unzip", "-q", "awscliv2.zip"])
            self.run(["sudo", "./aws/install", "--update"])
            self.run(["aws", "--version"])
        self.run_with_retry(
            ["make", "configure_ci"],
            extra_env={"DUCKDB_GIT_VERSION": self.duckdb_ref()},
        )
        self.install_extra_vcpkg_dependencies()

    def setup(self) -> None:
        self.inject_extension_config()
        getattr(self, f"setup_{self.platform}")()

    def build_environment(self) -> dict[str, str]:
        is_rtools = self.architecture in {"windows_amd64_rtools", "windows_amd64_mingw"}
        environment = {
            "DUCKDB_VERSION": duckdb_build_version(self.value("DUCKDB_VERSION")),
            "DUCKDB_COMMIT": self.value("DUCKDB_COMMIT"),
            "DUCKDB_PLATFORM": self.architecture,
            "DUCKDB_PLATFORM_RTOOLS": "1" if is_rtools else "0",
            "DUCKDB_GIT_VERSION": self.duckdb_ref(),
            "EXTENSION_NAME": self.required("CI_EXTENSION_NAME"),
            "EXTENSION_CANONICAL": self.value("CI_EXTENSION_CANONICAL"),
            "ENABLE_EXTENSION_AUTOINSTALL": "1",
            "ENABLE_EXTENSION_AUTOLOADING": "1",
            "DUCKDB_PREBUILT_LIBRARY": self.value("DUCKDB_PREBUILT_LIBRARY"),
            "DUCKDB_PREBUILT_EXTENSIONS": self.value("DUCKDB_PREBUILT_EXTENSIONS"),
        }
        if self.enabled("CI_USE_TEST_BUNDLE"):
            environment["BUILD_EXTENSIONS_ONLY"] = "1"
        if self.value("CI_EXTENSION_ARTIFACT_DIR"):
            environment["DUCKDB_PREBUILT_LIBRARY"] = ""
            environment["DUCKDB_PREBUILT_EXTENSIONS"] = ""
            environment["TEST_BUILD_TYPE"] = self.required("CI_BUILD_TYPE")
        if self.enabled("CI_LINUX_NATIVE_CONTAINER") and self.value("CI_CUDA_VERSION"):
            environment["VCPKG_CUDA_VERSION"] = self.value("CI_CUDA_VERSION")
            architectures = self.value("CI_CUDA_ARCHS").strip()
            if architectures:
                environment["CUDAARCHS"] = architectures
                environment["VCPKG_CUDA_ARCHITECTURES"] = architectures
        return environment

    def prepare_prebuilt_duckdb(self) -> None:
        artifact_name = self.value("CI_PREBUILT_DUCKDB_ARTIFACT")
        if not artifact_name:
            return

        artifact_root = Path(self.required("CI_PREBUILT_DUCKDB_PATH"))
        archives = [path for path in artifact_root.rglob(artifact_name) if path.is_file()]
        if not archives and self.value("CI_PREBUILT_DUCKDB_SOURCE") == "workflow":
            print(
                f"Prebuilt DuckDB artifact {artifact_name} is unavailable; "
                "building DuckDB from source.",
                flush=True,
            )
            self.set_environment("DUCKDB_PREBUILT_LIBRARY", "")
            self.set_environment("DUCKDB_PREBUILT_EXTENSIONS", "")
            return
        if len(archives) != 1:
            raise FileNotFoundError(
                f"expected one prebuilt DuckDB artifact named {artifact_name} below {artifact_root}, found {len(archives)}"
            )

        msvc = self.platform == "windows" and self.architecture not in {
            "windows_amd64_mingw",
            "windows_amd64_rtools",
        }
        library_name = "duckdb_static.lib" if msvc else "libduckdb_static.a"
        shell_library_name = "duckdb_shell.lib" if msvc else "libduckdb_shell.a"
        # optional capabilities built as their own archives next to the DuckDB library
        capability_library_names = (
            {"duckdb_httplib.lib", "duckdb_loadable_extensions.lib"}
            if msvc
            else {"libduckdb_httplib.a", "libduckdb_loadable_extensions.a"}
        )
        extension_prefix = "" if msvc else "lib"
        extension_suffix = "_extension.lib" if msvc else "_extension.a"
        with tarfile.open(archives[0], "r:gz") as bundle:
            selected_members: dict[str, tarfile.TarInfo] = {}
            extension_names: list[str] = []
            for member in bundle.getmembers():
                if not member.isfile():
                    continue
                name = Path(member.name).name
                if self.enabled("CI_USE_TEST_BUNDLE") and name in {
                    shell_library_name,
                    f"{extension_prefix}test{extension_suffix}",
                }:
                    continue
                is_extension = name.startswith(extension_prefix) and name.endswith(
                    extension_suffix
                )
                if (
                    name not in {library_name, shell_library_name}
                    and name not in capability_library_names
                    and not is_extension
                ):
                    continue
                if name in selected_members:
                    if name in {library_name, shell_library_name}:
                        raise ValueError(
                            f"expected one {name} in prebuilt DuckDB artifact {archives[0]}, found 2"
                        )
                    raise ValueError(
                        f"duplicate prebuilt library {name} in DuckDB artifact {archives[0]}"
                    )
                selected_members[name] = member
                if is_extension:
                    extension_names.append(
                        name[len(extension_prefix) : -len(extension_suffix)]
                    )

            if library_name not in selected_members:
                raise ValueError(
                    f"expected one {library_name} in prebuilt DuckDB artifact {archives[0]}, found 0"
                )
            if (
                self.enabled("CI_BUILD_DUCKDB_SHELL")
                and not self.enabled("CI_USE_TEST_BUNDLE")
                and shell_library_name not in selected_members
            ):
                raise ValueError(
                    f"expected one {shell_library_name} in prebuilt DuckDB artifact {archives[0]}, found 0"
                )

            destination_root = artifact_root / "extracted"
            destination_root.mkdir(parents=True, exist_ok=True)
            for name, member in selected_members.items():
                source = bundle.extractfile(member)
                if source is None:
                    raise ValueError(
                        f"could not read {name} from prebuilt DuckDB artifact {archives[0]}"
                    )
                with (destination_root / name).open("wb") as target:
                    shutil.copyfileobj(source, target)

        destination = artifact_root / "extracted" / library_name
        self.set_environment("DUCKDB_PREBUILT_LIBRARY", str(destination.resolve()))
        prebuilt_extensions = set(extension_names) - self.source_extensions()
        if self.enabled("CI_USE_TEST_BUNDLE"):
            prebuilt_extensions.discard("test")
        self.set_environment(
            "DUCKDB_PREBUILT_EXTENSIONS", ";".join(sorted(prebuilt_extensions))
        )

    def docker_workspace(self) -> str:
        build_directory = self.workspace.relative_to(self.repository_root)
        return str(PurePosixPath("/duckdb_build_dir") / build_directory.as_posix())

    def docker_path(self, path: str) -> str:
        return str(PurePosixPath(self.docker_workspace()) / PurePosixPath(path))

    def docker_arguments(self) -> list[str]:
        arguments = [
            "docker",
            "run",
            "--env-file=docker_env.txt",
            "-v",
            f"{self.repository_root}:/duckdb_build_dir",
            "-v",
            f"{self.workspace / '.ccache'}:/ccache_dir",
        ]
        if self.workspace != self.repository_root:
            arguments.extend(["--workdir", self.docker_workspace()])
        arguments.append(f"duckdb/{self.architecture}")
        return arguments

    def create_docker_environment(self) -> None:
        values = {
            "VCPKG_BINARY_SOURCES": self.value("VCPKG_BINARY_SOURCES"),
            "USE_MERGED_VCPKG_MANIFEST": self.value("USE_MERGED_VCPKG_MANIFEST"),
            "AWS_ACCESS_KEY_ID": self.value("AWS_ACCESS_KEY_ID"),
            "AWS_SECRET_ACCESS_KEY": self.value("AWS_SECRET_ACCESS_KEY"),
            "AWS_ENDPOINT_URL": self.value("AWS_ENDPOINT_URL"),
            "AWS_DEFAULT_REGION": self.value("AWS_DEFAULT_REGION"),
            "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
            "VCPKG_TARGET_TRIPLET": self.value("VCPKG_TARGET_TRIPLET"),
            "VCPKG_OVERLAY_TRIPLETS": self.docker_path(
                self.value("CI_VCPKG_OVERLAY_TRIPLETS")
            ),
            "VCPKG_OVERLAY_PORTS": self.docker_path(
                self.value("CI_VCPKG_OVERLAY_PORTS")
            ),
            "CUDAARCHS": self.value("CI_CUDA_ARCHS"),
            "VCPKG_CUDA_VERSION": self.value("CI_CUDA_VERSION"),
            "BUILD_SHELL": "1" if self.enabled("CI_BUILD_DUCKDB_SHELL") else "0",
            "OPENSSL_ROOT_DIR": self.docker_path(
                f"build/{self.value('CI_BUILD_TYPE')}/vcpkg_installed/{self.value('VCPKG_TARGET_TRIPLET')}"
            ),
            "OPENSSL_DIR": self.docker_path(
                f"build/{self.value('CI_BUILD_TYPE')}/vcpkg_installed/{self.value('VCPKG_TARGET_TRIPLET')}"
            ),
            "OPENSSL_USE_STATIC_LIBS": "true",
            "DUCKDB_VERSION": duckdb_build_version(self.value("DUCKDB_VERSION")),
            "DUCKDB_COMMIT": self.value("DUCKDB_COMMIT"),
            "DUCKDB_PLATFORM": self.architecture,
            "DUCKDB_GIT_VERSION": self.duckdb_ref(),
            "ENABLE_EXTENSION_AUTOINSTALL": "1",
            "ENABLE_EXTENSION_AUTOLOADING": "1",
            "EXTENSION_NAME": self.required("CI_EXTENSION_NAME"),
            "EXTENSION_CANONICAL": self.value("CI_EXTENSION_CANONICAL"),
            "LINUX_CI_IN_DOCKER": "1",
            "GITHUB_ACTIONS": "true",
            "CI": "true",
            "CCACHE_MAXSIZE": "5G",
            "SUBSET_EXTENSIONS_TESTS": self.value("CI_EXTENSIONS_TEST_SELECTION"),
            "DUCKDB_PREBUILT_EXTENSIONS": self.value("DUCKDB_PREBUILT_EXTENSIONS"),
            "BUILD_EXTENSIONS_ONLY": "1" if self.enabled("CI_USE_TEST_BUNDLE") else "",
        }
        values.update(test_environment(self.value("CI_TEST_CONFIG", "{}")))
        prebuilt_library = self.value("DUCKDB_PREBUILT_LIBRARY")
        if prebuilt_library:
            relative_library = Path(prebuilt_library).resolve().relative_to(
                self.workspace
            )
            values["DUCKDB_PREBUILT_LIBRARY"] = self.docker_path(
                relative_library.as_posix()
            )
        with (self.workspace / "docker_env.txt").open("w", encoding="utf-8") as handle:
            for key, value in values.items():
                value = value.rstrip("\r\n")
                if "\n" in value or "\r" in value:
                    raise ValueError(f"Docker environment value {key} contains a newline")
                handle.write(f"{key}={value}\n")

    def patch_sirius_cuda_vcpkg_manifest(
        self,
        command_prefix: Sequence[str] = (),
        *,
        extra_env: Mapping[str, str] | None = None,
    ) -> bool:
        extension = self.required("CI_EXTENSION_NAME")
        if (
            SIRIUS_CUDA_EXTENSION_PATTERN.fullmatch(extension) is None
            or not self.enabled("USE_MERGED_VCPKG_MANIFEST")
        ):
            return False

        manifest = "build/extension_configuration/vcpkg.json"
        temporary = f"{manifest}.tmp"
        self.run_with_retry(
            [*command_prefix, "make", "extension_configuration"],
            extra_env=extra_env,
        )
        self.run(
            [
                *command_prefix,
                "sh",
                "-c",
                f"jq {shlex.quote(SIRIUS_CUDA_VCPKG_OVERRIDES_JQ)} {manifest} > {temporary}",
            ],
            extra_env=extra_env,
        )
        self.run([*command_prefix, "mv", temporary, manifest], extra_env=extra_env)
        return True

    def build_linux(self, build_targets: Sequence[str] | None = None) -> None:
        targets = build_targets or [self.required("CI_BUILD_TYPE")]
        if self.enabled("CI_LINUX_NATIVE_CONTAINER"):
            environment = self.build_environment()
            manifest_patched = self.patch_sirius_cuda_vcpkg_manifest(
                extra_env=environment
            )
            build_command = ["make", *targets]
            if manifest_patched:
                build_command.append("EXTENSION_CONFIG_STEP=")
            self.run_with_retry(
                build_command,
                extra_env=environment,
            )
            return
        self.run(
            [
                "docker",
                "build",
                "--build-arg",
                f"vcpkg_url={self.required('CI_VCPKG_URL')}",
                "--build-arg",
                f"vcpkg_commit={self.required('CI_VCPKG_COMMIT')}",
                "--build-arg",
                f"extra_toolchains=;{self.value('CI_EXTRA_TOOLCHAINS').strip(';')};",
                "--build-arg",
                f"cuda_version={self.value('CI_CUDA_VERSION')}",
                "-t",
                f"duckdb/{self.architecture}",
                str(self.workspace / "extension-ci-tools" / "docker" / self.architecture),
            ]
        )
        self.create_docker_environment()
        self.install_extra_vcpkg_dependencies(docker=True)
        docker = self.docker_arguments()
        self.run_with_retry([*docker, "make", "configure_ci"])
        manifest_patched = self.patch_sirius_cuda_vcpkg_manifest(docker)
        build_command = [*docker, "make", *targets]
        if manifest_patched:
            build_command.append("EXTENSION_CONFIG_STEP=")
        self.run_with_retry(build_command)
        post_build = self.value("CI_POST_BUILD_COMMAND")
        if post_build:
            self.run(
                post_build,
                shell=True,
                extra_env={"MATRIX_RUNNER": self.value("CI_MATRIX_RUNNER")},
            )

    def build_macos(self) -> None:
        self.run(["make", self.required("CI_BUILD_TYPE")], extra_env=self.build_environment())

    def build_windows(self, build_target: str | Sequence[str] | None = None) -> None:
        environment = self.build_environment()
        extension_flags = (
            []
            if self.value("CI_EXTENSION_ARTIFACT_DIR")
            else [
                "-DCMAKE_C_COMPILER_LAUNCHER=ccache " "-DCMAKE_CXX_COMPILER_LAUNCHER=ccache"
            ]
        )
        if self.architecture == "windows_arm64" and self.value("CC", "cl") == "clang-cl":
            extension_flags.extend(
                [
                    "-DCMAKE_C_COMPILER_TARGET=arm64-pc-windows-msvc",
                    "-DCMAKE_CXX_COMPILER_TARGET=arm64-pc-windows-msvc",
                ]
            )
        # Static triplets have no vcpkg DLLs to deploy.
        if "static" in self.value("VCPKG_TARGET_TRIPLET").split("-"):
            extension_flags.append("-DVCPKG_APPLOCAL_DEPS=OFF")
        environment["EXT_FLAGS"] = " ".join(extension_flags)
        rtools = environment["DUCKDB_PLATFORM_RTOOLS"] == "1"
        commands = ["setlocal EnableDelayedExpansion"]
        if not rtools:
            target = {
                "windows_amd64": "vcvars64.bat",
                "windows_arm64": "vcvarsarm64.bat",
            }.get(self.architecture)
            if target:
                vs18_vcvars = (
                    "C:\\Program Files\\Microsoft Visual Studio\\18\\Enterprise"
                    f"\\VC\\Auxiliary\\Build\\{target}"
                )
                vs2022_vcvars = (
                    "C:\\Program Files\\Microsoft Visual Studio\\2022\\Enterprise"
                    f"\\VC\\Auxiliary\\Build\\{target}"
                )
                vcvars = vs18_vcvars if os.path.isfile(vs18_vcvars) else vs2022_vcvars
                # vcvars changes this cmd.exe process's environment, so the build
                # must remain in the same shell invocation.
                commands.append(f'call "{vcvars}"')
            # Keep this optional rename separate from the &&-chained build command.
            # Otherwise cmd.exe treats the build as part of the IF body and skips it
            # when Git's link.exe is not present.
            self.run(
                'if exist "C:\\Program Files\\Git\\usr\\bin\\link.exe" '
                'move "C:\\Program Files\\Git\\usr\\bin\\link.exe" '
                '"C:\\Program Files\\Git\\usr\\bin\\link-git.exe"',
                shell=True,
                extra_env=environment,
            )
        targets = [build_target] if isinstance(build_target, str) else build_target
        build_command = format_windows_command(
            [
                *self.retry_prefix(),
                "make",
                *(targets or [self.required("CI_BUILD_TYPE")]),
            ]
        )
        commands.append(build_command)
        self.run(" && ".join(commands), shell=True, extra_env=environment)

    def build_wasm(self) -> None:
        self.run_with_retry(["make", self.architecture], extra_env=self.build_environment())

    def build(self) -> None:
        prebuilt_source = self.value("CI_PREBUILT_DUCKDB_SOURCE")
        reuse_bundle = (
            self.platform != "wasm"
            and prebuilt_source in {"staged", "workflow"}
            and self.prepare_test_bundle()
        )
        self.set_environment("CI_USE_TEST_BUNDLE", "true" if reuse_bundle else "false")
        if prebuilt_source == "staged":
            if self.prebuilt():
                self.prepare_prebuilt_duckdb()
        elif prebuilt_source != "disabled":
            # An empty source preserves compatibility with workflows that only
            # configure CI_PREBUILT_DUCKDB_ARTIFACT.
            self.prepare_prebuilt_duckdb()
        if reuse_bundle and self.value("DUCKDB_PREBUILT_LIBRARY"):
            extensions = self.value("DUCKDB_PREBUILT_EXTENSIONS").split(";")
            self.set_environment(
                "DUCKDB_PREBUILT_EXTENSIONS",
                ";".join(name for name in extensions if name != "test"),
            )
        elif prebuilt_source in {"staged", "workflow"} and self.platform != "wasm":
            self.set_environment("CI_USE_TEST_BUNDLE", "false")
            self.set_environment("DUCKDB_PREBUILT_LIBRARY", "")
            self.set_environment("DUCKDB_PREBUILT_EXTENSIONS", "")
        getattr(self, f"build_{self.platform}")()

    def _run_tests(self) -> None:
        environment = self.build_environment()
        environment["SUBSET_EXTENSIONS_TESTS"] = self.value("CI_EXTENSIONS_TEST_SELECTION")
        environment.update(test_environment(self.value("CI_TEST_CONFIG", "{}")))
        target = f"test_{self.required('CI_BUILD_TYPE')}"

        if self.platform == "linux":
            if self.enabled("CI_LINUX_NATIVE_CONTAINER"):
                self.run(["make", target], extra_env=environment)
            else:
                self.run([*self.docker_arguments(), "make", target])
                environment["LINUX_CI_IN_DOCKER"] = "0"
                self.run(["make", target], extra_env=environment)
        elif self.platform == "macos":
            self.run(["make", target], extra_env=environment)
        elif self.platform == "windows":
            self.run(["make", target], extra_env=environment)

    def test(self) -> None:
        if self.enabled("CI_SKIP_TESTS"):
            print("Tests skipped by workflow input.")
            return
        if self.platform == "macos" and self.value("CI_OSX_BUILD_ARCH") != "arm64":
            print("Tests run only on the native macOS arm64 build.")
            return
        if self.platform == "wasm":
            print("The Wasm distribution job has no test target.")
            return

        repository = self.value("CI_EXTENSION_ARTIFACT_DIR")
        if repository:
            self._test_artifacts(Path(repository))
            return
        downloaded = self.workspace / ".ci" / "repository"
        if self.enabled("CI_USE_TEST_BUNDLE") or (
            downloaded.is_dir() and self.supports_test_bundle()
        ):
            self._run_bundle_tests()
            return
        self._run_tests()

    def artifact_path(self) -> str:
        all_extensions = self.enabled("CI_UPLOAD_ALL_EXTENSIONS")
        extension = self.required("CI_EXTENSION_NAME")
        if self.platform == "wasm":
            base = f"build/{self.architecture}"
            return (
                f"{base}/repository/**/*.duckdb_extension.wasm"
                if all_extensions
                else f"{base}/extension/{extension}/{extension}.duckdb_extension.wasm"
            )
        base = f"build/{self.required('CI_BUILD_TYPE')}"
        return (
            f"{base}/repository/**/*.duckdb_extension"
            if all_extensions
            else f"{base}/extension/{extension}/{extension}.duckdb_extension"
        )

    def print_rust_logs(self) -> None:
        if not self.enabled("CI_RUST_LOGS") or not self.enabled("CI_HAS_RUST"):
            return
        pattern = self.workspace / "build" / self.required("CI_BUILD_TYPE") / "rust" / "src" / "**" / "*build-*.log"
        logs = sorted(glob.glob(str(pattern), recursive=True))
        if not logs:
            print(f"No Rust build logs found under {pattern.parent}")
            return
        for filename in logs:
            print(f"Printing logs for file {filename}")
            print(Path(filename).read_text(encoding="utf-8", errors="replace"))
            print(f"Done printing logs for file {filename}")

    def upload(self) -> None:
        path = self.artifact_path()
        matches = sorted(
            Path(match)
            for match in glob.glob(str(self.workspace / path), recursive=True)
            if not (
                self.enabled("CI_USE_TEST_BUNDLE")
                and Path(match).name == "test.duckdb_extension"
            )
        )
        if not matches:
            raise FileNotFoundError(f"no artifact matched {path}")
        name = self.value("CI_ARTIFACT_NAME") or (
            f"{self.required('CI_EXTENSION_NAME')}-{self.required('DUCKDB_VERSION')}-extension-"
            f"{self.architecture}{self.value('CI_ARTIFACT_POSTFIX')}"
        )
        artifact_id = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
        staging = self.workspace / "ci-artifacts" / artifact_id
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)

        build_base = (
            self.workspace
            / "build"
            / (
                self.architecture
                if self.platform == "wasm"
                else self.required("CI_BUILD_TYPE")
            )
        )
        source_root = (
            build_base / "repository"
            if self.enabled("CI_UPLOAD_ALL_EXTENSIONS")
            else build_base / "extension" / self.required("CI_EXTENSION_NAME")
        )
        for source in matches:
            destination = staging / source.relative_to(source_root)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

        self.append_github_file("GITHUB_OUTPUT", "artifact_path", str(staging))
        self.append_github_file("GITHUB_OUTPUT", "artifact_name", name)
        self.print_rust_logs()

    def _test_artifacts(self, repository_root: Path) -> None:
        if not self.supports_test_bundle():
            print(
                "Combined extension tests skipped: this DuckDB checkout uses "
                "the legacy test runner.",
                flush=True,
            )
            return
        self.inject_extension_config()
        self.set_environment("CI_EXTENSION_ARTIFACT_DIR", str(repository_root))
        if self.prepare_test_bundle():
            self.set_environment("CI_USE_TEST_BUNDLE", "true")
            self._run_bundle_tests()
        else:
            self.set_environment("DUCKDB_PREBUILT_LIBRARY", "")
            self.set_environment("DUCKDB_PREBUILT_EXTENSIONS", "")
            self.set_environment("CI_USE_TEST_BUNDLE", "false")
            # The test jobs have no vcpkg of their own at the workflow's commit: the Linux image's and the
            # Windows runner's are older and lack the port versions the baseline names. The docker path needs
            # none (build_linux builds its image at CI_VCPKG_COMMIT); macOS is left as it was
            native = self.platform == "windows" or (
                self.platform == "linux" and self.enabled("CI_LINUX_NATIVE_CONTAINER")
            )
            if native and self.value("CI_VCPKG_URL") and self.value("CI_VCPKG_COMMIT"):
                # short on Windows, under RUNNER_TEMP
                root = Path(self.value("RUNNER_TEMP") or self.workspace / ".ci")
                self.install_vcpkg(root / "vcpkg-test-runtime")
            config = self.workspace / ".ci" / "test-runtime.cmake"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text("", encoding="utf-8")
            # The runtime is DuckDB with the extension's test dependencies only: its vcpkg manifest is the one
            # merged from what that build configures, not the extension's own, whose ports the runtime does not
            # need and the runner's vcpkg may not have at the versions it asks for
            targets = [
                self.required("CI_BUILD_TYPE"),
                f"EXT_CONFIG={config}",
                "EXTRA_EXTENSION_CONFIGS=",
                "USE_MERGED_VCPKG_MANIFEST=1",
                # the new-style build would sync only the extension configs' extensions, not the runtime's
                # test dependencies, and take its manifest from those: keep the Makefile's merged manifest
                "DUCKDB_NEW_EXTENSION_BUILD=",
            ]
            if self.platform == "windows":
                self.build_windows(targets)
            elif self.platform == "linux" and not self.enabled(
                "CI_LINUX_NATIVE_CONTAINER"
            ):
                targets[1] = f"EXT_CONFIG={self.docker_path('.ci/test-runtime.cmake')}"
                self.build_linux(targets)
            else:
                self.run_with_retry(
                    ["make", *targets], extra_env=self.build_environment()
                )
            self._run_bundle_tests()

    def prepare_test_repository(self) -> Path:
        build_dir = self.workspace / "build" / self.required("CI_BUILD_TYPE")
        downloaded = Path(
            self.value(
                "CI_EXTENSION_ARTIFACT_DIR", str(self.workspace / ".ci" / "repository")
            )
        )
        if not downloaded.is_dir():
            return build_dir / "repository"
        repository = self.workspace / ".ci" / "test-repository"
        if repository.exists():
            shutil.rmtree(repository)
        repository.mkdir(parents=True)
        artifacts = sorted(
            downloaded.iterdir(),
            key=lambda path: (
                not path.name.startswith("release-core-extensions-"),
                path.name,
            ),
        )
        for artifact in artifacts:
            if not artifact.is_dir():
                continue
            for platform_dir in sorted(artifact.glob(f"*/{self.architecture}")):
                destination = repository / platform_dir.parent.name / self.architecture
                shutil.copytree(platform_dir, destination, dirs_exist_ok=True)
        # Accept repositories supplied directly by older callers as well.
        for platform_dir in sorted(downloaded.glob(f"*/{self.architecture}")):
            destination = repository / platform_dir.parent.name / self.architecture
            shutil.copytree(platform_dir, destination, dirs_exist_ok=True)
        for platform_dir in sorted(
            (build_dir / "repository").glob(f"*/{self.architecture}")
        ):
            destination = repository / platform_dir.parent.name / self.architecture
            shutil.copytree(platform_dir, destination, dirs_exist_ok=True)
        print(f"Testing extensions from {repository}", flush=True)
        return repository

    def _run_bundle_tests(self) -> None:
        build_dir = self.workspace / "build" / self.required("CI_BUILD_TYPE")
        extension = build_dir / "extension" / "test" / "test.duckdb_extension"
        repository = self.prepare_test_repository()
        for platform_directory in repository.glob(f"*/{self.architecture}"):
            shutil.copy2(extension, platform_directory / extension.name)
        environment = self.build_environment()
        environment.update(test_environment(self.value("CI_TEST_CONFIG", "{}")))
        docker = self.platform == "linux" and not self.enabled(
            "CI_LINUX_NATIVE_CONTAINER"
        )

        def test_path(path: Path) -> str:
            if docker:
                return self.docker_path(path.relative_to(self.workspace).as_posix())
            return str(path)

        command = [
            "python3" if docker else sys.executable,
            test_path(self.workspace / "duckdb/scripts/ci/run_extension_autoload_tests.py"),
            "--duckdb",
            test_path(
                build_dir / ("duckdb.exe" if self.platform == "windows" else "duckdb")
            ),
            "--source-root",
            test_path(self.workspace / "duckdb"),
            "--test-root-directory",
            self.docker_workspace() if docker else str(self.workspace),
            "--extension-configs",
            test_path(self.workspace / "extension_config.cmake"),
            "--platform",
            self.architecture,
        ]
        if not json.loads(self.value("CI_EXTENSION_CONFIG_PATHS", "[]")):
            command.extend(["--test-root", test_path(self.workspace / "test")])
        loads = self.built_extension_loads(repository, test_path, docker)
        environment["LOCAL_EXTENSION_REPO"] = test_path(repository)

        def run_tests(arguments: Sequence[str]) -> None:
            if docker:
                docker_arguments = self.docker_arguments()
                self.run(
                    [
                        *docker_arguments[:-1],
                        "--env",
                        f"LOCAL_EXTENSION_REPO={test_path(repository)}",
                        docker_arguments[-1],
                        *arguments,
                    ]
                )
            else:
                self.run(arguments, extra_env=environment)

        if not loads:
            run_tests(command)
            return
        # `require` under --autoloading only installs an autoloadable extension and leaves loading to autoload,
        # which knows only the functions in DuckDB's own list of that extension's entries, a list that lags the
        # extensions' main branches: load the extensions the configs built up front, so the tests see all of
        # their functions
        run_tests(
            [*command, f"--test-flags={self.bundle_test_flags()} --on-init {shlex.quote(loads)}"]
        )
        if self.architecture != "linux_amd64":
            return
        # Loading up front skips the autoload of those extensions, so run the suite once more as before, without
        # it, and report rather than fail
        print("Running the extension tests once more with autoloading only (does not fail the job)", flush=True)
        try:
            run_tests(command)
        except subprocess.CalledProcessError:
            print(
                "::warning title=Autoload-only extension tests failed::The tests passed with the built "
                "extensions loaded up front but failed with autoloading alone. This may mean DuckDB's autoload "
                "list lacks some of their entries or an autoload route is broken; see the output above.",
                flush=True,
            )

    def bundle_test_flags(self) -> str:
        """The test flags run_extension_autoload_tests.py passes by default, which --test-flags replaces."""
        helper = self.workspace / "duckdb/scripts/ci/run_extension_autoload_tests.py"
        try:
            for node in ast.parse(helper.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "TEST_FLAGS" for target in node.targets
                ):
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str):
                        return value
        except (OSError, SyntaxError, ValueError) as error:
            print(f"Could not read TEST_FLAGS from {helper}: {error}", flush=True)
        print(f"Using the default test flags {DEFAULT_BUNDLE_TEST_FLAGS!r}", flush=True)
        return DEFAULT_BUNDLE_TEST_FLAGS

    def configured_extensions(self, test_path: Callable[[Path], str] = str, docker: bool = False) -> set[str]:
        """The extensions the configs build, evaluated as DuckDB's build does (include(), conditions, DONT_BUILD),
        dependencies without LOAD_TESTS included."""
        resolution = self.workspace / "duckdb/extension/extension_config_resolution.cmake"
        config = self.workspace / "extension_config.cmake"
        if not resolution.is_file() or not config.is_file():
            print(
                f"Not loading extensions up front: {resolution.name} or {config.name} is missing "
                "(DuckDB checkouts before the shared config resolution keep autoloading only)",
                flush=True,
            )
            return set()
        output = self.workspace / ".ci" / "built-extensions.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        exporter = self.workspace / "extension-ci-tools/scripts/export_built_extensions.cmake"
        if not exporter.is_file():
            if docker:
                print(f"Not loading extensions up front: {exporter} is missing for the container", flush=True)
                return set()
            exporter = Path(__file__).resolve().parent / "export_built_extensions.cmake"
        command = [
            "cmake",
            f"-DPROJECT_SOURCE_DIR={test_path(self.workspace / 'duckdb')}",
            f"-DEXTENSION_CONFIGS={test_path(config)}",
            f"-DCMAKE_SYSTEM_NAME={'Windows' if self.platform == 'windows' else 'Linux' if self.platform == 'linux' else 'Darwin'}",
            f"-DMUSL_ENABLED={'1' if 'musl' in self.architecture else '0'}",
            f"-DMINGW={'ON' if self.architecture.endswith(('_mingw', '_rtools')) else 'OFF'}",
            f"-DOUTPUT_FILE={test_path(output)}",
            "-P",
            test_path(exporter) if docker else str(exporter),
        ]
        if docker:
            # in the container the tests run in, with its environment
            command = [*self.docker_arguments(), *command]
        try:
            # an evaluation, not a CI step: run it directly, in the environment the build and the tests see, so
            # that conditions on it select what they select
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                cwd=self.workspace,
                env=self.subprocess_environment(self.build_environment()),
            )
            if completed.returncode != 0:
                print(
                    f"Not loading extensions up front: could not evaluate {config}:\n{completed.stdout}{completed.stderr}",
                    flush=True,
                )
                return set()
            return set(json.loads(output.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            print(f"Not loading extensions up front: could not evaluate {config}: {error}", flush=True)
            return set()

    def built_extension_loads(
        self, repository: Path, test_path: Callable[[Path], str], docker: bool = False
    ) -> str:
        """LOAD statements for the extensions the configs build, by path in the test repository."""
        statements = []
        for name in sorted(self.configured_extensions(test_path, docker)):
            files = sorted(repository.glob(f"*/{self.architecture}/{name}.duckdb_extension"))
            if len(files) != 1:
                print(
                    f"Not loading {name} up front: {len(files)} builds of it in {repository}",
                    flush=True,
                )
                continue
            path = test_path(files[0]).replace("'", "''")
            statements.append(f"LOAD '{path}';")
        return " ".join(statements)

    def supports_test_bundle(self) -> bool:
        helper = self.workspace / "duckdb/scripts/ci/run_extension_autoload_tests.py"
        return helper.is_file() and "--test-root-directory" in helper.read_text(
            encoding="utf-8"
        )

    def prepare_test_bundle(self) -> bool:
        if self.value("CI_PREBUILT_DUCKDB_SOURCE") == "disabled":
            return False
        artifact_name = self.value("CI_DUCKDB_TEST_ARTIFACT") or duckdb_test_artifact_name(
            self.architecture
        )
        if not artifact_name:
            return False
        if self.value("CI_BUILD_TYPE", "release") != "release":
            return False
        if not self.supports_test_bundle():
            return False
        artifact_root = Path(
            self.value(
                "CI_DUCKDB_TEST_PATH",
                str(self.workspace / ".ci" / "duckdb-test" / self.architecture),
            )
        )
        if self.value("CI_PREBUILT_DUCKDB_SOURCE") != "workflow":
            commit = self.capture(["git", "-C", "duckdb", "rev-parse", "HEAD"]).lower()
            if re.fullmatch(r"[a-f0-9]{40,64}", commit) is None:
                raise ValueError(f"invalid checked-out DuckDB commit: {commit}")
            base_url = self.value(
                "CI_PREBUILT_DUCKDB_BASE_URL", DEFAULT_PREBUILT_DUCKDB_BASE_URL
            ).rstrip("/")
            version = self.value("DUCKDB_VERSION")
            if STAGED_DUCKDB_VERSION_PATTERN.fullmatch(version) is None:
                try:
                    version = staged_duckdb_version(
                        commit, base_url, self._open_prebuilt_url
                    )
                except (OSError, urllib.error.URLError) as error:
                    self._prebuilt_cache_miss(
                        f"{base_url}/{commit[:10]}/latest_alpha_version.txt", error
                    )
                    return False
            url = (
                f"{base_url}/{commit[:10]}/{version}/duckdb/duckdb/"
                f"github_release/{artifact_name}"
            )
            artifact_root.mkdir(parents=True, exist_ok=True)
            destination = artifact_root / artifact_name
            try:
                self.download_staged_archive(url, destination)
            except (OSError, urllib.error.URLError) as error:
                self._prebuilt_cache_miss(url, error)
                return False

        archives = [
            path for path in artifact_root.rglob(artifact_name) if path.is_file()
        ]
        if not archives:
            print(
                f"DuckDB test artifact {artifact_name} is unavailable; "
                "building DuckDB from source.",
                flush=True,
            )
            return False
        if len(archives) != 1:
            raise FileNotFoundError(
                f"expected one DuckDB test artifact named {artifact_name} below {artifact_root}, "
                f"found {len(archives)}"
            )
        build_dir = self.workspace / "build" / self.required("CI_BUILD_TYPE")
        build_dir.mkdir(parents=True, exist_ok=True)
        executable_name = "duckdb.exe" if self.platform == "windows" else "duckdb"
        expected_names = {executable_name, "extension/test/test.duckdb_extension"}
        with tarfile.open(archives[0], "r:gz") as archive:
            members = archive.getmembers()
            if (
                len(members) != 2
                or {member.name for member in members} != expected_names
                or not all(member.isfile() for member in members)
            ):
                raise ValueError(
                    f"DuckDB test artifact {archives[0]} must contain only {sorted(expected_names)}"
                )
            for member in members:
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError(f"could not read {member.name} from {archives[0]}")
                destination = build_dir / member.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                with source, destination.open("wb") as target:
                    shutil.copyfileobj(source, target)
                destination.chmod(
                    member.mode | (0o111 if member.name == executable_name else 0)
                )
        print(f"Using DuckDB test binaries from {archives[0]}", flush=True)
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=(
            "resolve-version",
            "test-artifacts",
            "prebuilt-artifact",
            "cli-artifact",
            "checkout",
            "setup",
            "build",
            "test",
            "upload",
        ),
    )
    args = parser.parse_args()
    if args.phase == "test-artifacts":
        artifacts = derive_duckdb_test_artifacts(
            json.loads(os.environ["DUCKDB_BUILD_MATRICES"])
        )
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as handle:
            handle.write(f"duckdb_test_artifacts={json.dumps(artifacts)}\n")
        return
    if args.phase == "resolve-version":
        duckdb_version = os.environ.get("DUCKDB_VERSION", "")
        duckdb_commit = os.environ.get("DUCKDB_COMMIT", "")
        duckdb_tags: list[str] = []
        if not duckdb_version:
            duckdb_repository = os.environ.get(
                "CI_DUCKDB_GIT_REPOSITORY", DEFAULT_DUCKDB_REPOSITORY
            )
            try:
                duckdb_tags = fetch_duckdb_tags(duckdb_repository, duckdb_commit)
            except (OSError, subprocess.CalledProcessError) as error:
                print(
                    f"Could not fetch DuckDB tags from {duckdb_repository}: {error}",
                    flush=True,
                )
            print(
                f"DuckDB tags pointing at {duckdb_commit}: "
                + (", ".join(duckdb_tags) if duckdb_tags else "(none)"),
                flush=True,
            )
        resolved = resolve_duckdb_version(
            duckdb_version,
            duckdb_commit,
            duckdb_tags,
            os.environ.get(
                "CI_PREBUILT_DUCKDB_BASE_URL", DEFAULT_PREBUILT_DUCKDB_BASE_URL
            ),
        )
        if not resolved:
            raise ValueError("could not resolve the DuckDB version")
        print(f"Resolved DuckDB version: {resolved}", flush=True)
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with Path(output).open("a", encoding="utf-8") as handle:
                handle.write(f"version={resolved}\n")
                handle.write(f"release_line={duckdb_release_line(resolved)}\n")
        return

    runner = PhaseRunner()
    try:
        getattr(runner, args.phase.replace("-", "_"))()
    except subprocess.CalledProcessError as error:
        print(
            f"error: command failed with exit code {error.returncode}: "
            f"{format_command(error.cmd)}",
            file=sys.stderr,
        )
        raise SystemExit(error.returncode) from None


if __name__ == "__main__":
    main()
