"""The sandbox image's builds from one Containerfile: the plain sandbox when no target is given, the sandbox with .NET
and Godot (target dotnet) and the sandbox with Flutter (target flutter), each published by images.yml. Building them
is CI's; this checks they agree, and runs the scripts the images carry."""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SANDBOX = ROOT / "images" / "sandbox"
CONTAINERFILE = (SANDBOX / "Containerfile").read_text()
WORKFLOW = (ROOT / ".github" / "workflows" / "images.yml").read_text()


def test_a_build_with_no_target_is_still_the_plain_sandbox():
    stages = re.findall(r"^FROM (\S+)(?: AS (\S+))?$", CONTAINERFILE, re.MULTILINE)
    assert ("registry.fedoraproject.org/fedora:44", "sandbox") in stages
    assert ("sandbox", "dotnet") in stages and ("sandbox", "flutter") in stages
    assert stages[-1] == ("sandbox", "")  # the last stage is what a build without --target makes


def test_the_godot_check_project_builds_against_the_godot_the_image_installs():
    version = re.search(r"^ARG GODOT_VERSION=(\S+)$", CONTAINERFILE, re.MULTILINE)[1]
    project = (SANDBOX / "godot-check" / "check.csproj").read_text()
    assert f'Sdk="Godot.NET.Sdk/{version}"' in project
    # Godot's C# packages target .NET 8: its SDK (and runtime) is installed, and the project targets it.
    assert "<TargetFramework>net8.0</TargetFramework>" in project and "dotnet-sdk-8.0" in CONTAINERFILE
    config = (SANDBOX / "godot-nuget.config").read_text()
    assert 'value="/opt/godot/GodotSharp/Tools/nupkgs"' in config
    assert "COPY godot-nuget.config /etc/opt/NuGet/Config/" in CONTAINERFILE


def test_images_yml_builds_and_publishes_each_target():
    assert WORKFLOW.count("image: [burst-harness, burst-harness-sandbox, burst-harness-sandbox-dotnet, "
                          "burst-harness-sandbox-flutter,\n                burst-harness-gateway]") == 2  # built, then tagged
    for image in ("burst-harness-sandbox", "burst-harness-sandbox-dotnet", "burst-harness-sandbox-flutter"):
        assert f"- image: {image}\n" in WORKFLOW
    assert re.search(r"- image: burst-harness-sandbox\n(?:\s+#.*\n)?.*\n.*\n\s+target: sandbox\n", WORKFLOW)
    assert re.search(r"- image: burst-harness-sandbox-dotnet\n.*\n.*\n\s+target: dotnet\n", WORKFLOW)
    assert re.search(r"- image: burst-harness-sandbox-flutter\n.*\n.*\n\s+target: flutter\n", WORKFLOW)
    assert "target: ${{ matrix.target }}" in WORKFLOW
    # Flutter's Linux SDK and the Android build tools are x86_64 only: no arm64 build of it.
    assert re.search(r"exclude:\n\s+- image: burst-harness-sandbox-flutter\n\s+platform: linux/arm64\n", WORKFLOW)


def test_the_android_sdk_installer_pins_what_the_images_flutter_builds_with():
    version = re.search(r"^ARG FLUTTER_VERSION=(\S+)$", CONTAINERFILE, re.MULTILINE)[1]
    installer = (SANDBOX / "android-sdk-install").read_text()
    assert f"What Flutter {version} builds with" in installer  # bump them together
    assert "COPY android-sdk-install /usr/local/bin/android-sdk-install" in CONTAINERFILE
    assert os.stat(SANDBOX / "android-sdk-install").st_mode & stat.S_IXUSR
    # The Android SDK is fetched in the sandbox, never put in the image: its license doesn't allow handing it on.
    assert "sdkmanager" not in CONTAINERFILE.split("FROM sandbox AS flutter")[1]


def _installer(tmp_path, *args):
    """Runs android-sdk-install against tmp_path's SDK, with a PATH that has no curl: anything fetched fails."""
    env = {"PATH": "/usr/bin:/bin", "ANDROID_HOME": str(tmp_path / "sdk"), "HOME": str(tmp_path)}
    return subprocess.run(["sh", str(SANDBOX / "android-sdk-install"), *args], env=env, capture_output=True,
                          text=True, check=False)


def test_the_android_sdk_installer_returns_at_once_when_everything_is_there(tmp_path):
    sdk = tmp_path / "sdk"
    (sdk / "cmdline-tools" / "latest" / "bin").mkdir(parents=True)
    tool = sdk / "cmdline-tools" / "latest" / "bin" / "sdkmanager"
    tool.write_text("#!/bin/sh\necho sdkmanager ran >&2\nexit 1\n")
    tool.chmod(0o755)
    for package in ("platform-tools", "platforms/android-36", "build-tools/35.0.0", "ndk/28.2.13676358",
                    "cmake/3.22.1"):
        (sdk / package).mkdir(parents=True)
        (sdk / package / "package.xml").write_text("<package/>")
    done = _installer(tmp_path)
    assert done.returncode == 0 and done.stderr == ""
    # A package named on the command line that isn't there yet is installed, through sdkmanager.
    more = _installer(tmp_path, "build-tools;36.0.0")
    assert more.returncode != 0 and "installing" in more.stderr and "build-tools;36.0.0" in more.stderr
    assert "sdkmanager ran" in more.stderr


def test_the_android_sdk_installer_needs_android_home(tmp_path):
    ran = subprocess.run(["sh", str(SANDBOX / "android-sdk-install")], env={"PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True, check=False)
    assert ran.returncode != 0 and "ANDROID_HOME is not set" in ran.stderr


# What burst-sandbox-init runs, linked into a PATH of its own: a machine's own java (CI's has one) stays off it.
INIT_TOOLS = ("cat", "chmod", "cp", "dirname", "grep", "jq", "mkdir", "mktemp", "mv", "rm", "tr")


def _init(tmp_path, **env):
    """Runs burst-sandbox-init with no Claude config layers, a java on PATH only when _java put one there, and
    `env`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in INIT_TOOLS:
        found = shutil.which(tool)
        if found and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(found)
    base = {"PATH": str(bin_dir), "HOME": str(tmp_path / "home"),
            "BURST_CLAUDE_CONFIG_DIR": str(tmp_path / "none")}
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run([shutil.which("sh"), str(SANDBOX / "burst-sandbox-init")], env=base | env, capture_output=True,
                          text=True, check=False)


def _java(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "java").write_text("#!/bin/sh\n")
    (bin_dir / "java").chmod(0o755)


def test_gradle_is_given_the_proxy_where_there_is_a_java(tmp_path):
    _java(tmp_path)
    gradle = tmp_path / "cache" / "gradle"
    gradle.mkdir(parents=True)
    (gradle / "gradle.properties").write_text("org.gradle.daemon=false\nsystemProp.https.proxyHost=10.0.0.9\n")
    ran = _init(tmp_path, HTTPS_PROXY="http://10.248.0.128:3128", NO_PROXY="localhost,127.0.0.1",
                GRADLE_USER_HOME=str(gradle))
    assert ran.returncode == 0, ran.stderr
    assert (gradle / "gradle.properties").read_text() == (
        "org.gradle.daemon=false\n"  # the file's own lines are kept; its old proxy is replaced
        "systemProp.http.proxyHost=10.248.0.128\nsystemProp.http.proxyPort=3128\n"
        "systemProp.https.proxyHost=10.248.0.128\nsystemProp.https.proxyPort=3128\n"
        "systemProp.http.nonProxyHosts=localhost|127.0.0.1\n")
    again = _init(tmp_path, HTTPS_PROXY="http://10.248.0.128:3128", NO_PROXY="localhost,127.0.0.1",
                  GRADLE_USER_HOME=str(gradle))
    assert again.returncode == 0 and (gradle / "gradle.properties").read_text().count("proxyHost") == 2


def test_gradle_is_left_alone_without_a_java_or_a_proxy(tmp_path):
    assert _init(tmp_path, HTTPS_PROXY="http://10.248.0.128:3128").returncode == 0  # no java
    assert not (tmp_path / "home" / ".gradle").exists()
    _java(tmp_path)
    assert _init(tmp_path).returncode == 0  # no proxy: the network is the container's own
    assert not (tmp_path / "home" / ".gradle").exists()
    assert _init(tmp_path, https_proxy="http://10.0.0.1:3128").returncode == 0  # the lower-case spelling
    assert "systemProp.https.proxyPort=3128" in (tmp_path / "home" / ".gradle" / "gradle.properties").read_text()


def test_ow_is_built_from_a_pinned_commit_and_only_its_binary_kept():
    """A stage of its own builds outwait from a release's commit, and the sandbox copies just `ow` (ow_hook)."""
    assert re.search(r"^ARG OUTWAIT_COMMIT=[0-9a-f]{40}$", CONTAINERFILE, re.MULTILINE)
    sandbox = CONTAINERFILE.split("AS sandbox\n", 1)[1].split("\nFROM ", 1)[0]
    assert "COPY --from=outwait /opt/outwait/bin/ow /usr/local/bin/ow" in sandbox


def test_the_sandboxs_pid_1_is_an_init_that_reaps():
    # ow's job supervisors are handed to PID 1 when their parent exits; unreaped, each kept a keyring until execs failed.
    entrypoints = re.findall(r"^ENTRYPOINT (.+)$", CONTAINERFILE, re.MULTILINE)
    assert entrypoints == ['["/usr/libexec/catatonit/catatonit", "--", "burst-sandbox-init", "--"]']  # every target's
    packages = CONTAINERFILE.split("FROM registry.fedoraproject.org/fedora:44 AS sandbox")[1].split("&& dnf clean all")[0]
    assert re.search(r"\scatatonit\s", packages)
    assert re.search(r'^CMD \["sleep", "infinity"\]$', CONTAINERFILE, re.MULTILINE)
