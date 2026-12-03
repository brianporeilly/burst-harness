"""The sandbox image's two builds from one Containerfile: the plain sandbox when no target is given, and the sandbox
with .NET and Godot (target dotnet), each published by images.yml. Building them is CI's; this checks they agree."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SANDBOX = ROOT / "images" / "sandbox"
CONTAINERFILE = (SANDBOX / "Containerfile").read_text()
WORKFLOW = (ROOT / ".github" / "workflows" / "images.yml").read_text()


def test_a_build_with_no_target_is_still_the_plain_sandbox():
    stages = re.findall(r"^FROM (\S+)(?: AS (\S+))?$", CONTAINERFILE, re.MULTILINE)
    assert stages[0] == ("registry.fedoraproject.org/fedora:44", "sandbox")
    assert ("sandbox", "dotnet") in stages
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
                          "burst-harness-gateway]") == 2  # built, then tagged
    for image in ("burst-harness-sandbox", "burst-harness-sandbox-dotnet"):
        assert f"- image: {image}\n" in WORKFLOW
    assert re.search(r"- image: burst-harness-sandbox\n(?:\s+#.*\n)?.*\n.*\n\s+target: sandbox\n", WORKFLOW)
    assert re.search(r"- image: burst-harness-sandbox-dotnet\n.*\n.*\n\s+target: dotnet\n", WORKFLOW)
    assert "target: ${{ matrix.target }}" in WORKFLOW
