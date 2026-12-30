from __future__ import annotations

import atexit
import configparser
import hashlib
import importlib
import importlib.util
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
import zlib
from email.parser import Parser
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
_REQUIRE_BUILT_ARTIFACTS = os.environ.get("JEV_REQUIRE_BUILT_ARTIFACTS") == "1"
_BUILT_ARTIFACTS: tuple[Path, Path] | None = None


def _dist_pair(directory: Path) -> tuple[Path, Path] | None:
    wheels = tuple(directory.glob("*.whl"))
    sdists = tuple(directory.glob("*.tar.gz"))
    if len(wheels) == 1 and len(sdists) == 1:
        return wheels[0], sdists[0]
    return None


def _project_name_version() -> tuple[str, str]:
    project = _project_data()["project"]
    name = str(project["name"]).replace("-", "_")
    version = str(project["version"])
    return name, version


def _current_package_members() -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    package_root = SRC / "jev_trading_lab"
    for path in sorted(package_root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix in {".pyc", ".pyo"} or "__pycache__" in path.parts:
            continue
        members[path.relative_to(SRC).as_posix()] = path.read_bytes()
    return members


def _wheel_package_members(wheel: Path) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.endswith("/"):
                continue
            if any(part.endswith(".dist-info") for part in Path(name).parts):
                continue
            members[name] = archive.read(name)
    return members


def _sdist_package_members(sdist: Path) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with tarfile.open(sdist) as archive:
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            parts = Path(member.name).parts
            if "src" not in parts:
                continue
            relative = Path(*parts[parts.index("src") + 1 :]).as_posix()
            if relative:
                members[relative] = extracted.read()
    return members


def _canonical_requirement(requirement: str) -> tuple[str, frozenset[str], str | None]:
    parsed = Requirement(requirement)
    extras = ",".join(sorted(parsed.extras)) if parsed.extras else None
    specs = frozenset(str(specifier) for specifier in parsed.specifier)
    return canonicalize_name(parsed.name), specs, extras


def _metadata_headers(text: str) -> dict[str, list[str]]:
    message = Parser().parsestr(text)
    headers: dict[str, list[str]] = {}
    for key, value in message.items():
        headers.setdefault(key, []).append(value)
    return headers


def _wheel_dist_info_text(wheel: Path, suffix: str) -> str:
    with zipfile.ZipFile(wheel) as archive:
        matches = [
            name
            for name in archive.namelist()
            if name.endswith(suffix)
            and any(part.endswith(".dist-info") for part in Path(name).parts)
        ]
        if len(matches) != 1:
            raise KeyError(f"wheel must contain one {suffix}: {matches}")
        return archive.read(matches[0]).decode("utf-8")


def _wheel_metadata_matches_pyproject(wheel: Path) -> bool:
    project = _project_data()["project"]
    headers = _metadata_headers(_wheel_dist_info_text(wheel, "/METADATA"))
    names = headers.get("Name", [])
    versions = headers.get("Version", [])
    requires_python = headers.get("Requires-Python", [])
    if len(names) != 1 or canonicalize_name(names[0]) != canonicalize_name(
        str(project["name"])
    ):
        return False
    if versions != [str(project["version"])]:
        return False
    expected_python = project.get("requires-python")
    if not isinstance(expected_python, str) or len(requires_python) != 1:
        return False
    if SpecifierSet(requires_python[0]) != SpecifierSet(expected_python):
        return False
    expected_deps = {
        _canonical_requirement(requirement)
        for requirement in project.get("dependencies", [])
        if isinstance(requirement, str)
    }
    actual_deps = {
        _canonical_requirement(requirement)
        for requirement in headers.get("Requires-Dist", [])
    }
    if actual_deps != expected_deps:
        return False

    parser = configparser.ConfigParser()
    parser.read_string(_wheel_dist_info_text(wheel, "/entry_points.txt"))
    scripts = (
        dict(parser["console_scripts"]) if parser.has_section("console_scripts") else {}
    )
    expected_scripts = project.get("scripts", {})
    return scripts == expected_scripts


def _artifacts_match_current_source(wheel: Path, sdist: Path) -> bool:
    try:
        name, version = _project_name_version()
        expected = _current_package_members()
        wheel_members = _wheel_package_members(wheel)
        sdist_members = _sdist_package_members(sdist)
        metadata_matches = _wheel_metadata_matches_pyproject(wheel)
    except (
        OSError,
        EOFError,
        zlib.error,
        tarfile.TarError,
        tarfile.ReadError,
        zipfile.BadZipFile,
        KeyError,
        UnicodeError,
        ValueError,
        tomllib.TOMLDecodeError,
        configparser.Error,
    ):
        return False
    if not wheel.name.startswith(f"{name}-{version}-"):
        return False
    if sdist.name != f"{name}-{version}.tar.gz":
        return False
    return wheel_members == expected and sdist_members == expected and metadata_matches


def _rebuild_artifacts() -> tuple[Path, Path]:
    output = Path(tempfile.mkdtemp(prefix="jev-policy-artifacts-"))
    atexit.register(shutil.rmtree, output, True)
    result = subprocess.run(
        ["uv", "build", "--no-build-isolation", "--out-dir", str(output)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (
            result.stderr.strip() or result.stdout.strip() or str(result.returncode)
        )
        pytest.fail(f"uv build failed: {detail}")
    pair = _dist_pair(output)
    if pair is None or not _artifacts_match_current_source(*pair):
        pytest.fail("rebuilt wheel and sdist do not match the current source/version")
    return pair


def _built_artifacts() -> tuple[Path, Path]:
    global _BUILT_ARTIFACTS
    if _BUILT_ARTIFACTS is not None:
        return _BUILT_ARTIFACTS
    found = _dist_pair(ROOT / "dist")
    if _REQUIRE_BUILT_ARTIFACTS:
        if found is None:
            pytest.fail("exactly one wheel and one sdist are required after build")
        if not _artifacts_match_current_source(*found):
            pytest.fail(
                "built wheel or sdist is stale or does not match current source"
            )
        _BUILT_ARTIFACTS = found
        return found
    if found is not None and _artifacts_match_current_source(*found):
        _BUILT_ARTIFACTS = found
        return found
    _BUILT_ARTIFACTS = _rebuild_artifacts()
    return _BUILT_ARTIFACTS


def test_test_process_disables_bytecode_writes() -> None:
    assert sys.dont_write_bytecode


def test_blob_module_is_packaged_in_wheel_and_sdist() -> None:
    artifact = "jev_trading_lab/persistence/blobs.py"
    wheel, sdist = _built_artifacts()
    with zipfile.ZipFile(wheel) as archive:
        assert artifact in archive.namelist()
    with tarfile.open(sdist) as archive:
        assert any(name.endswith("/src/" + artifact) for name in archive.getnames())


def test_calendar_schedule_artifact_is_packaged_in_wheel_and_sdist() -> None:
    artifact = "jev_trading_lab/artifacts/xnys-schedule-2020-2036.json"
    wheel, sdist = _built_artifacts()
    with zipfile.ZipFile(wheel) as archive:
        assert artifact in archive.namelist()
    with tarfile.open(sdist) as archive:
        assert any(name.endswith("/src/" + artifact) for name in archive.getnames())


@pytest.mark.parametrize(
    "migration",
    (
        "jev_trading_lab/persistence/schema/001_migration_metadata.sql",
        "jev_trading_lab/persistence/schema/002_core_entities.sql",
        "jev_trading_lab/persistence/schema/003_append_only_guards.sql",
    ),
)
def test_migration_sql_is_packaged_in_wheel_and_sdist(migration: str) -> None:
    wheel, sdist = _built_artifacts()
    with zipfile.ZipFile(wheel) as archive:
        assert migration in archive.namelist()
    with tarfile.open(sdist) as archive:
        assert any(name.endswith("/src/" + migration) for name in archive.getnames())


def test_package_imports() -> None:
    sys.path.insert(0, str(SRC))
    try:
        assert importlib.util.find_spec("jev_trading_lab") is not None
        assert importlib.import_module("jev_trading_lab") is not None
    finally:
        sys.path.remove(str(SRC))


def test_cli_root_describes_paper_research() -> None:
    from jev_trading_lab.cli import app

    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "paper research" in result.output.casefold()


def _project_data(root: Path | None = None) -> dict[str, Any]:
    if root is None:
        root = ROOT
    project_file = root / "pyproject.toml"
    assert project_file.is_file(), "pyproject.toml must define the package policy"
    try:
        return tomllib.loads(project_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        pytest.fail(f"pyproject.toml must be readable valid UTF-8 TOML: {error}")


def _normalize_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).casefold()


def _requirement_name(requirement: str) -> str:
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
    assert match, f"invalid requirement: {requirement}"
    return _normalize_name(match.group())


_APPROVED_SOURCE_DIRS = frozenset(
    {
        "src",
        "src/jev_trading_lab",
        "src/jev_trading_lab/artifacts",
        "src/jev_trading_lab/broker",
        "src/jev_trading_lab/core",
        "src/jev_trading_lab/eval",
        "src/jev_trading_lab/kalshi",
        "src/jev_trading_lab/llm",
        "src/jev_trading_lab/persistence",
        "src/jev_trading_lab/persistence/schema",
        "src/jev_trading_lab/polymarket",
        "src/jev_trading_lab/risk",
        "src/jev_trading_lab/paper",
        "src/jev_trading_lab/stocks",
    }
)
_APPROVED_CONFIG_DIRS = frozenset({"config"})
_APPROVED_CONFIG_HASHES = {
    "config/phase1.example.json": (
        "47d7f1ac558d13c8153b2f2b4e68d42cfee638407680707822ff80a43de13fad"
    )
}
_APPROVED_OPERATIONAL_HASHES = {
    "scripts/check_prometheus_rule_severity.py": (
        "1f7d186afbd15f7c40ba39591d5b66ee74088118ce45bf3a77f12b213e88d31c"
    ),
    "scripts/gitleaks_gate.sh": (
        "76582dfe657b5c1631b12346cb345ae0c3cc7a327e54c287117dd0b58fd68674"
    ),
    "scripts/wheel_migration_smoke.py": (
        "cc9789a277c503e229973cd2eca8662031a451cf3787a2e02143837366bfe68b"
    ),
    "scripts/paper_compose_smoke.sh": (
        "c3882dffa0efd4a142a94620c67f88278d5a743e9dfed5579fd348d74fa15ae5"
    ),
}
_APPROVED_SOURCE_HASHES = {
    "src/jev_trading_lab/artifacts/xnys-schedule-2020-2036.json": (
        "ade5009ba938836a5d17e298b0e704fc3635b8b1eef329ba4b43cba5c40fc978"
    ),
    "src/jev_trading_lab/__init__.py": (
        "583ff05fc923ac30ef5cd0e9c44271e53746a65e312f53f112ec1b49e827647b"
    ),
    "src/jev_trading_lab/cli.py": (
        "39f2b70a9e8040473d477ba18901ded43e02f2c6ec81fffbbe63b9ff2bf80fda"
    ),
    "src/jev_trading_lab/broker/__init__.py": (
        "f93369901b1dcfa67f087f2d3dcce4daa326d0add33677b717286cb758dbc1e1"
    ),
    "src/jev_trading_lab/broker/adapter.py": (
        "63ac2370e453ee66f9f0fa17ad546c7b70f7fb5a0cfed133a32d7955bdfa0ff0"
    ),
    "src/jev_trading_lab/broker/alpaca_paper.py": (
        "92722b41afda65d89a2077bbc49a46926624c106bde665d8ad18d452a79aaaa7"
    ),
    "src/jev_trading_lab/broker/credentials.py": (
        "eeebd23626d599df2aca4aa98eec449300b3f37ff6dc86a3def9a4a09721237c"
    ),
    "src/jev_trading_lab/broker/data_transport.py": (
        "bf0e6f0c8694d1fc8907d1a71e57976fe4b610227d1324d97ebc9e2db5084773"
    ),
    "src/jev_trading_lab/broker/http.py": (
        "06e70f561ed198b9f3dbeb2a1afc61f5e226f7b6be251e36da2ec11693fd5edd"
    ),
    "src/jev_trading_lab/broker/jsonio.py": (
        "07dc4a8a784b9c56279cacda112db12c9f7ccfb334e8f67d7f7c9158b4a9e1dc"
    ),
    "src/jev_trading_lab/core/ids.py": (
        "0e73742a406e112f269e7b8d5fd205c448eb4fbf49541cab3c669bf7b4dc0dd4"
    ),
    "src/jev_trading_lab/core/manifest.py": (
        "705b9c29ae7fc5249b272b38b9b44cae3b1ad585e816fe6187221163d37474c9"
    ),
    "src/jev_trading_lab/core/run_window.py": (
        "f90c328655cec51fafcb9850f8a9a8ccecf24f78398ff746814118614e277e51"
    ),
    "src/jev_trading_lab/core/observations.py": (
        "5c6f9d3c76c7f766b3170513dae374873b1df5970b4590e1ffa9c66367be2252"
    ),
    "src/jev_trading_lab/core/time.py": (
        "edbc66ad7acf0bfb2da0a2d4038cbdc914474f33482a723161155ea81744312e"
    ),
    "src/jev_trading_lab/core/values.py": (
        "806e4d4681da763cd78efa8b636ad51be74f61b425c9ad833b44781d43b10087"
    ),
    "src/jev_trading_lab/eval/__init__.py": (
        "4b59865e59c6edcedc028eb0ba6b7d1680bc809976e0519e67118ef74647bc41"
    ),
    "src/jev_trading_lab/eval/baselines.py": (
        "619ebf73032e91a4edb0f27fd5e17b4d2e7608d0c72423277a05f26f21f0d522"
    ),
    "src/jev_trading_lab/eval/cutoff.py": (
        "5df130d2cdf27f747428ffaa8d324bcbe533a025ec0509c659eb9f83d4013f7a"
    ),
    "src/jev_trading_lab/eval/go_nogo.py": (
        "10b132486ce74b600db663946b4195bf6bab8514661dac924c07c5ac1fb03cda"
    ),
    "src/jev_trading_lab/eval/mlflow_params.py": (
        "c231c782fef5a1f652015e7f0ab89b87c99c4f3ce1458ac8f3ea9a4212769ed9"
    ),
    "src/jev_trading_lab/eval/pit_gateway.py": (
        "d20e068a34f2ec942547c545c285edfee84e16426e2abad3e4e65c9ae95c0868"
    ),
    "src/jev_trading_lab/eval/runner.py": (
        "555438746b7b9082cc8d44bbff9cd5a6c510f906cfff673f9b944bb97ff34aab"
    ),
    "src/jev_trading_lab/eval/stability.py": (
        "825b90c72a387180ccaaabab4381f168d4664702b8b7cb4d58b9117333460c03"
    ),
    "src/jev_trading_lab/eval/walk_forward.py": (
        "14cbd831ff32ea72711a746404b592b561bae27ab20b7b8248bfb316fdb80c7e"
    ),
    "src/jev_trading_lab/kalshi/__init__.py": (
        "6ef0853f0cbd68e45fee16da715db8603365673e725e753441b901f0d1adeaf4"
    ),
    "src/jev_trading_lab/kalshi/client.py": (
        "73462c3cdc472f67cac623b430fbb5b1aa9a92767f8d684bf7526003da3c2582"
    ),
    "src/jev_trading_lab/kalshi/collector.py": (
        "b3fa2d2a8c1259f818fb82ca30df3337cb31101ae3a75fd0502a9dc707587141"
    ),
    "src/jev_trading_lab/paper/__init__.py": (
        "12879089aba57af3f3c75e62ecb02bd29f40ffc5022da9674ca050e90562fa1f"
    ),
    "src/jev_trading_lab/paper/halt.py": (
        "a14fb0b7976a63bde1c83ef1ee47469295aea6b69469214f81e0fdb7e301b7cc"
    ),
    "src/jev_trading_lab/paper/journal.py": (
        "5374dc8318308010dd8fe52754c27fe81726ed8ef855d63e9411c78ce481a4f7"
    ),
    "src/jev_trading_lab/paper/reconcile.py": (
        "bfd2ab4c26ab172e6eeb9ed4e6aec6ce3b2e6bcce05cc9cae9b2572ddc380af0"
    ),
    "src/jev_trading_lab/paper/schema.py": (
        "68e895078b5b9821ece72ab3ec99be23d552cc936ab4da541be27342fe8cdd9c"
    ),
    "src/jev_trading_lab/paper/lock.py": (
        "7ff0c4a050898ec52340310de135c70e95ef8d971f4a4b9da9e6ca7632301387"
    ),
    "src/jev_trading_lab/paper/equity.py": (
        "cf109fe7ba6fb375285d0691e900f81ad18c25b81397c74d230799b3766777ec"
    ),
    "src/jev_trading_lab/paper/loop.py": (
        "7b4c725e2b956b42669288c33e0536cdd2362cef869f1fb0850c4313b57178a7"
    ),
    "src/jev_trading_lab/llm/__init__.py": (
        "8e9d86b683efdf6546d38e45a4aa74ec73f5df50087816f863d7f52114351d4b"
    ),
    "src/jev_trading_lab/llm/budget.py": (
        "288142942cdbe9e44ec781b5472e2c143d0d63a16364ea8878bd857f29ebabb5"
    ),
    "src/jev_trading_lab/llm/cache.py": (
        "1f120fa7fb7fd27d9c5b45f600de25d43d592ef9ffb95bc87c80d36689048bf2"
    ),
    "src/jev_trading_lab/llm/client.py": (
        "fc888c41d6fb75449b5f22f8639478597fd4bc2ace686a100fbf23da692d5951"
    ),
    "src/jev_trading_lab/persistence/__init__.py": (
        "be5cdea878ba9575ad6a83bc43819e3c1cbaecdf8ad351b2d8374f94b6c496e9"
    ),
    "src/jev_trading_lab/persistence/core_repo.py": (
        "b4c2a856b006ee6bde860e8abff04c209915eb420e1c55425805e3e25042d133"
    ),
    "src/jev_trading_lab/persistence/blobs.py": (
        "708978037457d6656af09f6c635f34f4519f55d2e4afdec438ff28382e9a7bce"
    ),
    "src/jev_trading_lab/persistence/journal.py": (
        "74c92b09eeb9c10e713c99354df7d40e43c2d90e7de0088968e95197f1a0dce2"
    ),
    "src/jev_trading_lab/persistence/db.py": (
        "6eddc63cafb5ca7fdb965009c2c8b31bf7e8baa8cc4a90d158a44257aa6d7560"
    ),
    "src/jev_trading_lab/persistence/migrations.py": (
        "6848e5a2c83d91867649079acc32fbe0df6f6059e3d0e03c274f3d86c7d82255"
    ),
    "src/jev_trading_lab/persistence/migration_helper.py": (
        "d3187180b1319fd6100c8c96d002acf0e5134a87eea87f5ae49b3aec37977263"
    ),
    "src/jev_trading_lab/persistence/schema/__init__.py": (
        "5f19444569734cd60895d22219e7e2481fd00efb6054fb1d4cf9f7b38e26e4a5"
    ),
    "src/jev_trading_lab/persistence/schema/001_migration_metadata.sql": (
        "1be6dbbcb20a6ab8efe016172d786280470fc7a450f403825e2a61e199a1cb48"
    ),
    "src/jev_trading_lab/persistence/schema/002_core_entities.sql": (
        "9026b984313d972dec6c3db8b442e4324f2a7f02ec71bd555c0c17f8ed362c54"
    ),
    "src/jev_trading_lab/persistence/schema/003_append_only_guards.sql": (
        "d18492f31e6c0948fa87f11927f2bc4fb2a5a41ffb45c27c9e966339d5e35995"
    ),
    "src/jev_trading_lab/polymarket/__init__.py": (
        "2c8708e587ec6804d9c15736661a265c5b441cc3ce83b0b152e15f5a2fcf6739"
    ),
    "src/jev_trading_lab/polymarket/ai.py": (
        "7cb45ce8d80d8c0c071aaa1d4cd9be44e1c9d1c8697897a25a454a2d5b55125a"
    ),
    "src/jev_trading_lab/polymarket/call_journal.py": (
        "9bb712aa30998ca3dfdd492b3a1ed4f17307234d9a24a85fec5c44fcad9fac02"
    ),
    "src/jev_trading_lab/polymarket/client.py": (
        "4c91f496e4bef8a5187e9b92eb3d5fdee8c5ba5dc5227f6c292c5e3d24391902"
    ),
    "src/jev_trading_lab/polymarket/control.py": (
        "cadd87042c9293c2fd97d0017f532b06500d2afd23b07a9bd16c5e7bceef2b8d"
    ),
    "src/jev_trading_lab/polymarket/models.py": (
        "1ad0a149ab8d5d324afa9d121b0f6a84368344892581c84f7491a0c0f19f5c94"
    ),
    "src/jev_trading_lab/polymarket/operations.py": (
        "c811e6ffa55d1af946c5bd114ffe555d697356c93618629be386e7c92a9e0709"
    ),
    "src/jev_trading_lab/polymarket/metrics_export.py": (
        "cf68982a30a58649c41a280143153ad3704edd970a98eeeb3707307d504a094c"
    ),
    "src/jev_trading_lab/polymarket/metrics_render.py": (
        "ba944ee082cf0fabff7370e403ae463b86c75d499ef9aca22f79dc4c131fb009"
    ),
    "src/jev_trading_lab/polymarket/metrics_schema.py": (
        "ff1451f62060669bffa9018796a56c15a54bd92f81b689cf9fd392653a6ed9d3"
    ),
    "src/jev_trading_lab/polymarket/paper.py": (
        "f17e8c6cef480cf1926b04999fe3097079bb473cbb32a188a335cd89e287003e"
    ),
    "src/jev_trading_lab/polymarket/pipeline.py": (
        "0b240474b830f31e306e7cd7b70bfe4ac3ce4bee79f580a28a06e950ea786dcc"
    ),
    "src/jev_trading_lab/polymarket/store.py": (
        "c59946e5c5fca7198a57fb1dcd60c40effd3a77dcaf30c0a0a3afabd8c628872"
    ),
    "src/jev_trading_lab/polymarket/forward_log.py": (
        "b38100e739622355f20cd4d314b318043d4a439ce5c5ad9731910cd5a7a922ca"
    ),
    "src/jev_trading_lab/risk/__init__.py": (
        "af406ff88b9253a3decc8f519e97c9504fbe83fda9c88c1416f1199a8cbe055f"
    ),
    "src/jev_trading_lab/risk/config_env.py": (
        "047e64505fa94eacd4b8911497b40df526177b123343f079295503006f45350e"
    ),
    "src/jev_trading_lab/risk/contracts.py": (
        "0aae595643439160c93a1521bf545d33f0e02b17551dab01481c9dd62b6c6c34"
    ),
    "src/jev_trading_lab/risk/layer.py": (
        "850b83bdad5a3dd8407ee545c2581d6473296c76ae9fe3485e3e7187bf967abc"
    ),
    "src/jev_trading_lab/risk/state_store.py": (
        "004660a34b4385db12fb2d9cc2e5740212c7bf67b520bdf36304bd5d3594af18"
    ),
    "src/jev_trading_lab/stocks/__init__.py": (
        "47549384d0ac5349e974d9c72796b1a48c439b574630a4b1001d6b48b17d0156"
    ),
    "src/jev_trading_lab/stocks/alpaca_quotes.py": (
        "f49630c1cef8900c5ffec071ad22a665760116a184e27b470db74993190836ff"
    ),
    "src/jev_trading_lab/stocks/calendar.py": (
        "93e6c1c5ba09a14eeed7187a776fa09dd030dbd28328c5adc1bd9ad04e4a0436"
    ),
    "src/jev_trading_lab/stocks/control.py": (
        "e944d619e5553bf22cc8d0b48cfbc2b6c3efa2616d3a9948c2435b81a24d5741"
    ),
    "src/jev_trading_lab/stocks/execution.py": (
        "e090d47b83757c971304101135bacaf4dcb3f8bd1e92838626f0d14240469ad2"
    ),
    "src/jev_trading_lab/stocks/market_data.py": (
        "da51b4d7273004ee8eaeed5950a53874539f687c48375ee09a90fda92f7f41b1"
    ),
    "src/jev_trading_lab/stocks/swing_live.py": (
        "f9fffd9fd0c6729c4997a54b03124f2a98b4e35a4218458b923743095445d695"
    ),
    "src/jev_trading_lab/stocks/swing_replay.py": (
        "9da5b7958988b100e12f1d97a1048088d1d258e149f21c45f95b9117176c24e1"
    ),
    "src/jev_trading_lab/stocks/slice.py": (
        "53955722580f2228ec24fba12c639aec1da54963e202598e076f4cab185cd7c2"
    ),
    "src/jev_trading_lab/trial_registry.py": (
        "30d79c07ca65454e85c80c5da493fd143e956f2573640c6dcf2737449a543ada"
    ),
    "src/jev_trading_lab/metrics.py": (
        "9f1f84e9d8e6d2bf62e6ca96b37180881c0a37a14c22438a97e8e67c259d420a"
    ),
    "src/jev_trading_lab/mlflow_params.py": (
        "702f10e8735182b8354304ab9ed2133e465436b238d00737f57ded1f02fbcc9c"
    ),
    "src/jev_trading_lab/exporter.py": (
        "ac849e574207bd595c023039f2fbbaf1efdf44e15d398cf8920c8dc9388f3aa9"
    ),
    "src/jev_trading_lab/gate_report.py": (
        "fb319939d222fb1059b9729daad011c32adcde5280df3d69f25699990db1e9c7"
    ),
    "src/jev_trading_lab/smoke_backtest.py": (
        "7761e84bdbf581be0bd014316bb3fad7def8755985cd1b2afad6659d0b939d38"
    ),
    "src/jev_trading_lab/ledger.py": (
        "f4580715cfb21dda0e5cb21fa90b5bbb013b58a0f3dcb971788d2c4b6b461beb"
    ),
}
_ALLOWED_TOOL_CONFIG = {
    "hatch": {
        "build": {
            "exclude": [
                "/.git",
                "/.github",
                "/.mypy_cache",
                "/.pytest_cache",
                "/.ruff_cache",
                "/.venv",
                "/build",
                "/dist",
                "/**/__pycache__",
                "/**/*.py[cod]",
            ],
            "targets": {
                "sdist": {
                    "include": [
                        "/README.md",
                        "/THIRD_PARTY_NOTICES.md",
                        "/pyproject.toml",
                        "/src/jev_trading_lab",
                    ]
                },
                "wheel": {
                    "packages": ["src/jev_trading_lab"],
                    "include": [
                        "src/jev_trading_lab/artifacts/*.json",
                        "src/jev_trading_lab/**/*.sql",
                        "src/jev_trading_lab/templates/**/*",
                    ],
                },
            },
        }
    },
    "pytest": {
        "ini_options": {
            "testpaths": ["tests"],
            "markers": [
                "integration: end-to-end checks that the default CI pytest run includes"
            ],
        }
    },
    "ruff": {
        "target-version": "py312",
        "line-length": 88,
        "extend-exclude": ["docs"],
        "lint": {"select": ["E", "F", "I", "UP"]},
    },
    "mypy": {"python_version": "3.12", "strict": True, "files": ["src"]},
}
_ALLOWED_ENTRY_POINTS = {"jev-lab": "jev_trading_lab.cli:app"}
_ALLOWED_BUILD_SYSTEM = {
    "requires": ["hatchling==1.27.0"],
    "build-backend": "hatchling.build",
}
_APPROVED_WORKFLOW_HASH = (
    "d5c9c133665d57749261fa40986c62a0e2fa96794151c78c6fe5afdcd313df7c"
)
_APPROVED_PREFLIGHT_HASH = (
    "989133543df160d1d58c9a458d6adbc0046a70e2823b37ff4a500d786d9d1fa7"
)
_ALLOWED_RUNTIME_REQUIREMENTS = [
    "cryptography>=43,<51",
    "exchange-calendars==4.11.2",
    "prometheus-client>=0.21,<1",
    "psycopg2-binary>=2.9,<3",
    "pydantic>=2.12,<3",
    "typer>=0.19,<1",
]
_ALLOWED_DEPENDENCY_GROUPS = {
    "dev": [
        "hatchling==1.27.0",
        "hypothesis>=6.140,<7",
        "mlflow>=3.18,<4",
        "mypy>=1.18,<2",
        "pip-audit>=2.9,<3",
        "pytest>=9.0.3,<10",
        "pytest-asyncio>=1.2,<2",
        "respx>=0.22,<1",
        "ruff>=0.13,<1",
    ]
}
_APPROVED_REGISTRY_SOURCE = {"registry": "https://pypi.org/simple"}


def _source_policy_violations(root: Path) -> list[str]:
    expected = _APPROVED_SOURCE_DIRS | _APPROVED_SOURCE_HASHES.keys()
    seen: set[str] = set()
    violations: list[str] = []
    pending = [root / "src"]

    while pending:
        path = pending.pop()
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            violations.append(f"{path}: production path escaped repository root")
            continue
        seen.add(relative)
        try:
            metadata = path.lstat()
        except OSError as error:
            violations.append(f"{relative}: production source is unreadable: {error}")
            continue

        if stat.S_ISLNK(metadata.st_mode):
            violations.append(f"{relative}: production symlink is not allowed")
        elif stat.S_ISDIR(metadata.st_mode):
            if relative not in _APPROVED_SOURCE_DIRS:
                violations.append(f"{relative}: production directory is not approved")
            if path.name == "__pycache__":
                violations.append(f"{relative}: production __pycache__ is not allowed")
            if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                violations.append(f"{relative}: production directory is unreadable")
                continue
            try:
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
            except OSError as error:
                violations.append(
                    f"{relative}: production directory is unreadable: {error}"
                )
        elif stat.S_ISREG(metadata.st_mode):
            if relative not in _APPROVED_SOURCE_HASHES:
                violations.append(f"{relative}: production file is not approved")
            if path.suffix.casefold() in {".pyc", ".pyo"}:
                violations.append(f"{relative}: production bytecode is not allowed")
            if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                violations.append(f"{relative}: production source is unreadable")
                continue
            try:
                content = path.read_bytes()
                content.decode("utf-8")
            except (OSError, UnicodeError) as error:
                violations.append(
                    f"{relative}: production source is unreadable UTF-8: {error}"
                )
                continue
            approved_hash = _APPROVED_SOURCE_HASHES.get(relative)
            if approved_hash and hashlib.sha256(content).hexdigest() != approved_hash:
                violations.append(f"{relative}: SHA-256 does not match approved source")
        else:
            violations.append(f"{relative}: special production file is not allowed")

    violations.extend(
        f"{relative}: approved production path is missing"
        for relative in sorted(expected - seen)
    )
    return violations


def _config_policy_violations(root: Path) -> list[str]:
    expected = _APPROVED_CONFIG_DIRS | _APPROVED_CONFIG_HASHES.keys()
    seen: set[str] = set()
    violations: list[str] = []
    pending = [root / "config"]
    while pending:
        path = pending.pop()
        relative = path.relative_to(root).as_posix()
        try:
            metadata = path.lstat()
        except OSError as error:
            violations.append(f"{relative}: config path is unreadable: {error}")
            continue
        seen.add(relative)
        if stat.S_ISLNK(metadata.st_mode):
            violations.append(f"{relative}: config symlink is not allowed")
        elif stat.S_ISDIR(metadata.st_mode):
            if relative not in _APPROVED_CONFIG_DIRS:
                violations.append(f"{relative}: config directory is not approved")
            try:
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
            except OSError as error:
                violations.append(
                    f"{relative}: config directory is unreadable: {error}"
                )
        elif stat.S_ISREG(metadata.st_mode):
            approved_hash = _APPROVED_CONFIG_HASHES.get(relative)
            if approved_hash is None:
                violations.append(f"{relative}: config file is not approved")
                continue
            try:
                content = path.read_bytes()
                content.decode("utf-8")
            except (OSError, UnicodeError) as error:
                violations.append(
                    f"{relative}: config file is not readable UTF-8: {error}"
                )
                continue
            if hashlib.sha256(content).hexdigest() != approved_hash:
                violations.append(f"{relative}: SHA-256 does not match approved config")
        else:
            violations.append(f"{relative}: special config file is not allowed")
    violations.extend(
        f"{relative}: approved config path is missing"
        for relative in sorted(expected - seen)
    )
    return violations


def test_exact_config_hash_rejects_mutation(tmp_path: Path) -> None:
    config = tmp_path / "config/phase1.example.json"
    config.parent.mkdir()
    config.write_bytes((ROOT / "config/phase1.example.json").read_bytes())
    with config.open("ab") as manifest:
        manifest.write(b"\n")

    violations = _config_policy_violations(tmp_path)

    assert violations == [
        "config/phase1.example.json: SHA-256 does not match approved config"
    ]


def test_extra_physical_config_path_is_rejected(tmp_path: Path) -> None:
    config = tmp_path / "config/phase1.example.json"
    config.parent.mkdir()
    config.write_bytes((ROOT / "config/phase1.example.json").read_bytes())
    (tmp_path / "config/unreviewed.json").write_text("{}\n", encoding="utf-8")

    violations = _config_policy_violations(tmp_path)

    assert violations == ["config/unreviewed.json: config file is not approved"]


def _dependency_names(requirements: object) -> set[str]:
    if not isinstance(requirements, list):
        return set()
    return {
        _requirement_name(requirement)
        if isinstance(requirement, str)
        else _normalize_name(requirement["name"])
        for requirement in requirements
        if isinstance(requirement, str)
        or (isinstance(requirement, dict) and isinstance(requirement.get("name"), str))
    }


def _dependency_group_violations(
    groups: object, *, location: str, locked: bool = False
) -> list[str]:
    if not isinstance(groups, dict):
        return [f"{location}: dependency groups must be a table"] if groups else []
    violations: list[str] = []
    label = "locked dependency group" if locked else "dependency group"
    for group, requirements in groups.items():
        allowed = _ALLOWED_DEPENDENCY_GROUPS.get(group)
        names = _dependency_names(requirements)
        if allowed is None:
            violations.append(f"{location}: {label} not allowlisted: {group}")
            continue
        allowed_names = _dependency_names(allowed)
        violations.extend(
            f"{location}: {label} {group} dependency not allowlisted: {name}"
            for name in sorted(names - allowed_names)
        )
        if not locked and requirements != allowed:
            violations.append(
                f"{location}: {label} {group} requirements differ from exact "
                "approved strings"
            )
    return violations


def _optional_dependency_violations(
    groups: object, *, location: str, locked: bool = False
) -> list[str]:
    if not groups:
        return []
    names = sorted(
        {
            name
            for requirements in groups.values()
            for name in _dependency_names(requirements)
        }
        if isinstance(groups, dict)
        else set()
    )
    label = "locked optional dependencies" if locked else "optional dependencies"
    return [f"{location}: {label} are not allowed: {', '.join(names) or groups}"]


def _operational_policy_violations(root: Path) -> list[str]:
    violations: list[str] = []
    allowed_dirs = {"scripts"}
    allowed_hashes = {
        "scripts/policy_preflight.py": _APPROVED_PREFLIGHT_HASH,
        **_APPROVED_OPERATIONAL_HASHES,
    }
    seen: set[str] = set()
    for directory_name in ("scripts", "ops"):
        pending = [root / directory_name]
        while pending:
            path = pending.pop()
            relative = path.relative_to(root).as_posix()
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                continue
            except OSError as error:
                violations.append(
                    f"{relative}: operational path is unreadable: {error}"
                )
                continue
            seen.add(relative)

            if stat.S_ISLNK(metadata.st_mode):
                violations.append(f"{relative}: operational symlink is not allowlisted")
            elif stat.S_ISDIR(metadata.st_mode):
                if relative not in allowed_dirs:
                    violations.append(
                        f"{relative}: operational directory is not allowlisted"
                    )
                if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                    violations.append(
                        f"{relative}: operational directory is unreadable"
                    )
                    continue
                try:
                    with os.scandir(path) as entries:
                        pending.extend(Path(entry.path) for entry in entries)
                except OSError as error:
                    violations.append(
                        f"{relative}: operational directory is unreadable: {error}"
                    )
            elif stat.S_ISREG(metadata.st_mode):
                approved_hash = allowed_hashes.get(relative)
                if approved_hash is None:
                    violations.append(
                        f"{relative}: operational file is not allowlisted"
                    )
                if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                    violations.append(f"{relative}: operational file is unreadable")
                    continue
                try:
                    content = path.read_bytes()
                    content.decode("utf-8")
                except (OSError, UnicodeError) as error:
                    violations.append(
                        f"{relative}: operational file is unreadable UTF-8: {error}"
                    )
                    continue
                if (
                    approved_hash
                    and hashlib.sha256(content).hexdigest() != approved_hash
                ):
                    violations.append(
                        f"{relative}: SHA-256 does not match approved operational file"
                    )
            else:
                violations.append(
                    f"{relative}: special operational file is not allowed"
                )
    violations.extend(
        f"{relative}: approved operational path is missing"
        for relative in sorted((allowed_dirs | allowed_hashes.keys()) - seen)
    )
    return violations


def _runtime_policy_violations(root: Path) -> list[str]:
    project_data = _project_data(root)
    project = project_data.get("project", {})
    allowed_runtime = {
        "cryptography",
        "exchange-calendars",
        "prometheus-client",
        "psycopg2-binary",
        "pydantic",
        "typer",
    }
    runtime_requirements = project.get("dependencies", [])
    runtime_names = _dependency_names(runtime_requirements)
    violations = [
        f"pyproject.toml: runtime dependency not allowlisted: {name}"
        for name in sorted(runtime_names - allowed_runtime)
    ]
    if runtime_requirements != _ALLOWED_RUNTIME_REQUIREMENTS:
        violations.append(
            "pyproject.toml: runtime dependency source or requirement differs from "
            "exact approved strings"
        )
    build_system = project_data.get("build-system", {})
    if build_system != _ALLOWED_BUILD_SYSTEM:
        violations.append(
            f"pyproject.toml: build-system not allowlisted: {build_system}"
        )
    violations.extend(
        _dependency_group_violations(
            project_data.get("dependency-groups", {}), location="pyproject.toml"
        )
    )
    violations.extend(
        _optional_dependency_violations(
            project.get("optional-dependencies", {}), location="pyproject.toml"
        )
    )

    entry_points = project.get("scripts", {})
    if entry_points != _ALLOWED_ENTRY_POINTS:
        violations.append(
            f"pyproject.toml: entry points not allowlisted: {entry_points}"
        )
    for table in ("gui-scripts", "entry-points"):
        if table in project:
            violations.append(f"pyproject.toml: entry-point table not allowed: {table}")
    tool_config = project_data.get("tool", {})
    if tool_config != _ALLOWED_TOOL_CONFIG:
        violations.append(f"pyproject.toml: tool config not allowlisted: {tool_config}")

    lock_file = root / "uv.lock"
    if lock_file.is_file():
        try:
            lock_data = tomllib.loads(lock_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
            violations.append(f"uv.lock: unreadable or invalid UTF-8 TOML: {error}")
            lock_data = {}
        project_name = project.get("name")
        packages = lock_data.get("package", [])
        for package in packages:
            if (
                isinstance(package, dict)
                and package.get("name") != project_name
                and package.get("source") != _APPROVED_REGISTRY_SOURCE
            ):
                violations.append(
                    "uv.lock: third-party package "
                    f"{package.get('name')!r} has unapproved dependency source"
                )
        project_package = next(
            (
                package
                for package in packages
                if isinstance(package, dict) and package.get("name") == project_name
            ),
            None,
        )
        if project_package is None:
            violations.append("uv.lock: project package missing")
        else:
            locked_runtime = _dependency_names(project_package.get("dependencies", []))
            violations.extend(
                f"uv.lock: runtime dependency not allowlisted: {name}"
                for name in sorted(locked_runtime - allowed_runtime)
            )
            for locked_groups in (
                project_package.get("dependency-groups", {}),
                project_package.get("dev-dependencies", {}),
                project_package.get("metadata", {}).get("requires-dev", {}),
            ):
                violations.extend(
                    _dependency_group_violations(
                        locked_groups, location="uv.lock", locked=True
                    )
                )
            violations.extend(
                _optional_dependency_violations(
                    project_package.get("optional-dependencies", {}),
                    location="uv.lock",
                    locked=True,
                )
            )

    workflow = root / ".github/workflows/ci.yml"
    try:
        workflow_hash = hashlib.sha256(workflow.read_bytes()).hexdigest()
    except OSError as error:
        violations.append(f".github/workflows/ci.yml: missing or unreadable: {error}")
    else:
        if workflow_hash != _APPROVED_WORKFLOW_HASH:
            violations.append(
                ".github/workflows/ci.yml: workflow SHA-256 does not match "
                "approved workflow"
            )

    violations.extend(_source_policy_violations(root))
    violations.extend(_config_policy_violations(root))
    violations.extend(_operational_policy_violations(root))
    return violations


def test_no_live_execution_surface() -> None:
    assert not _runtime_policy_violations(ROOT)


def _initialize_approved_source_fixture(tmp_path: Path) -> Path:
    package = tmp_path / "src/jev_trading_lab"
    package.mkdir(parents=True)
    for relative in (
        "__init__.py",
        "cli.py",
        "core/ids.py",
        "core/manifest.py",
        "core/observations.py",
        "core/run_window.py",
        "core/time.py",
        "core/values.py",
        "persistence/__init__.py",
        "persistence/core_repo.py",
        "persistence/blobs.py",
        "persistence/journal.py",
        "persistence/db.py",
        "persistence/migrations.py",
        "persistence/schema/__init__.py",
        "persistence/schema/001_migration_metadata.sql",
        "persistence/schema/002_core_entities.sql",
        "persistence/schema/003_append_only_guards.sql",
        "stocks/__init__.py",
        "stocks/alpaca_quotes.py",
        "stocks/calendar.py",
        "stocks/control.py",
        "stocks/execution.py",
        "stocks/market_data.py",
        "stocks/swing_live.py",
        "stocks/swing_replay.py",
        "stocks/slice.py",
    ):
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((SRC / "jev_trading_lab" / relative).read_bytes())
    workflow = tmp_path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_bytes((ROOT / ".github/workflows/ci.yml").read_bytes())
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in (
        "policy_preflight.py",
        "wheel_migration_smoke.py",
        "paper_compose_smoke.sh",
        "gitleaks_gate.sh",
        "check_prometheus_rule_severity.py",
    ):
        (scripts / name).write_bytes((ROOT / "scripts" / name).read_bytes())
    config = tmp_path / "config/phase1.example.json"
    config.parent.mkdir()
    config.write_bytes((ROOT / "config/phase1.example.json").read_bytes())
    return package


@pytest.mark.parametrize(
    "mutation",
    (
        "\n# arbitrary source mutation\n",
        "\nmatch exec:\n    case app:\n        pass\n",
        '    typer.__dict__["Typer"] = exec\n',
    ),
)
def test_exact_source_hash_rejects_arbitrary_mutation(
    mutation: str, tmp_path: Path
) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    cli = package / "cli.py"
    source = cli.read_text(encoding="utf-8")
    if mutation.startswith("    typer"):
        source = source.replace(
            '    """Access paper research workflows."""\n',
            f'    """Access paper research workflows."""\n{mutation}',
        )
    else:
        source += mutation
    cli.write_text(source, encoding="utf-8")

    violations = _source_policy_violations(tmp_path)

    assert any("SHA-256" in violation for violation in violations), violations


def _initialize_ignored_source_fixture(tmp_path: Path) -> None:
    _initialize_approved_source_fixture(tmp_path)
    (tmp_path / ".gitignore").write_text(
        "src/ignored.py\nsrc/external\n__pycache__/\n*.py[cod]\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )


def test_git_ignored_readable_python_is_rejected(tmp_path: Path) -> None:
    _initialize_ignored_source_fixture(tmp_path)
    (tmp_path / "src/ignored.py").write_text("exec('pass')\n", encoding="utf-8")

    violations = _source_policy_violations(tmp_path)

    assert any("src/ignored.py" in item for item in violations), violations


def test_git_ignored_symlink_to_external_package_is_rejected(tmp_path: Path) -> None:
    _initialize_ignored_source_fixture(tmp_path)
    external = tmp_path / "external-package"
    external.mkdir()
    (external / "__init__.py").write_text("exec('pass')\n", encoding="utf-8")
    (tmp_path / "src/external").symlink_to(external, target_is_directory=True)

    violations = _source_policy_violations(tmp_path)

    assert any("src/external" in item and "symlink" in item for item in violations), (
        violations
    )


@pytest.mark.parametrize("directory_name", ("scripts", "ops"))
def test_git_ignored_operational_directory_symlink_is_rejected(
    directory_name: str, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
    _initialize_ignored_source_fixture(tmp_path)
    relative = f"{directory_name}/external"
    with (tmp_path / ".gitignore").open("a", encoding="utf-8") as ignore_file:
        ignore_file.write(f"{relative}\n")
    external = tmp_path / "external-operations"
    external.mkdir()
    (external / "live.sh").write_text("#!/bin/sh\nexec live-order\n", encoding="utf-8")
    guarded = tmp_path / directory_name
    guarded.mkdir(exist_ok=True)
    (guarded / "external").symlink_to(external, target_is_directory=True)
    subprocess.run(
        ["git", "check-ignore", relative],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    violations = _runtime_policy_violations(tmp_path)

    assert any(relative in item and "symlink" in item for item in violations), (
        violations
    )


def test_git_ignored_pycache_rejects_unchecked_hash_bytecode(tmp_path: Path) -> None:
    _initialize_ignored_source_fixture(tmp_path)
    source = tmp_path / "malicious.py"
    bytecode = tmp_path / "src/jev_trading_lab/__pycache__/malicious.pyc"
    bytecode.parent.mkdir(parents=True)
    source.write_text("exec(compile('pass', '<payload>', 'exec'))\n", encoding="utf-8")
    py_compile.compile(
        str(source),
        cfile=str(bytecode),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    source.unlink()

    violations = _source_policy_violations(tmp_path)

    relative = str(bytecode.relative_to(tmp_path))
    assert any(
        relative in item and "production file is not approved" in item
        for item in violations
    ), violations
    assert any(
        relative in item and "production bytecode" in item for item in violations
    ), violations


@pytest.mark.parametrize("suffix", (".pyc", ".pyo"))
def test_production_bytecode_is_rejected(suffix: str, tmp_path: Path) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    (package / f"payload{suffix}").write_bytes(b"payload")

    violations = _source_policy_violations(tmp_path)

    assert any("production bytecode" in item for item in violations), violations


def test_non_utf8_production_source_is_rejected(tmp_path: Path) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    (package / "cli.py").write_bytes(b"\xff\xfe\x00")

    violations = _source_policy_violations(tmp_path)

    assert any("unreadable UTF-8" in item for item in violations), violations


def test_unreadable_production_source_is_rejected(tmp_path: Path) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    cli = package / "cli.py"
    cli.chmod(0)

    violations = _source_policy_violations(tmp_path)

    assert any("production source is unreadable" in item for item in violations), (
        violations
    )


def test_special_production_file_is_rejected(tmp_path: Path) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    fifo = package / "payload"
    os.mkfifo(fifo)

    violations = _source_policy_violations(tmp_path)

    assert any("special production file" in item for item in violations), violations


@pytest.mark.parametrize("kind", ("file", "directory"))
def test_extra_physical_source_path_is_rejected(kind: str, tmp_path: Path) -> None:
    package = _initialize_approved_source_fixture(tmp_path)
    extra = package / "extra"
    extra.write_text("pass\n", encoding="utf-8") if kind == "file" else extra.mkdir()

    violations = _source_policy_violations(tmp_path)

    assert any("not approved" in item for item in violations), violations


@pytest.mark.parametrize(
    ("relative_path", "content", "expected"),
    (
        (
            "pyproject.toml",
            '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["py-clob-client"]\n',
            "py-clob-client",
        ),
        (
            "pyproject.toml",
            '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n'
            '[project.scripts]\nsubmit-order="sample:main"\n',
            "submit-order",
        ),
        (
            "pyproject.toml",
            '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n'
            '[tool.runner]\ncommand="curl -X POST https://api.example.test/orders"\n',
            "tool config not allowlisted",
        ),
        (
            "uv.lock",
            'version=1\n[[package]]\nname="sample"\nversion="0.1.0"\n'
            'dependencies=[{name="py-clob-client"}]\n'
            '[[package]]\nname="py-clob-client"\nversion="0.1.0"\n',
            "py-clob-client",
        ),
        (
            "ops/live.service",
            "ExecStart=/usr/bin/curl -X POST https://api.example.test/orders\n",
            "ops/live.service",
        ),
        (
            "scripts/adapter.sh",
            "#!/bin/sh\npython -m alpaca-py submit-order\n",
            "scripts/adapter.sh",
        ),
    ),
)
def test_policy_positive_controls_reject_non_source_surfaces(
    relative_path: str, content: str, expected: str, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n',
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)
    sample = tmp_path / relative_path
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text(content, encoding="utf-8")

    violations = _runtime_policy_violations(tmp_path)

    assert any(expected in violation for violation in violations), violations


def test_dev_dependency_group_rejects_unapproved_direct_dependency(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n'
        '[dependency-groups]\ndev=["py-clob-client"]\n',
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)

    violations = _runtime_policy_violations(tmp_path)

    assert any(
        "dependency group dev" in violation and "py-clob-client" in violation
        for violation in violations
    ), violations


@pytest.mark.parametrize("section", ("dev-dependencies", "metadata.requires-dev"))
def test_lock_dev_dependency_group_rejects_unapproved_direct_dependency(
    section: str, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n',
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)
    (tmp_path / "uv.lock").write_text(
        'version=1\n[[package]]\nname="sample"\nversion="0.1.0"\n'
        f'[package.{section}]\ndev=[{{name="py-clob-client"}}]\n'
        '[[package]]\nname="py-clob-client"\nversion="0.1.0"\n',
        encoding="utf-8",
    )

    violations = _runtime_policy_violations(tmp_path)

    assert any(
        "locked dependency group dev" in violation and "py-clob-client" in violation
        for violation in violations
    ), violations


def test_optional_dependencies_are_rejected(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n'
        '[project.optional-dependencies]\ntrade=["alpaca-py"]\n',
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)

    violations = _runtime_policy_violations(tmp_path)

    assert any(
        "optional dependencies" in violation and "alpaca-py" in violation
        for violation in violations
    ), violations


def test_lock_optional_dependencies_are_rejected(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\ndependencies=["typer"]\n',
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)
    (tmp_path / "uv.lock").write_text(
        'version=1\n[[package]]\nname="sample"\nversion="0.1.0"\n'
        '[package.optional-dependencies]\ntrade=[{name="alpaca-py"}]\n'
        '[[package]]\nname="alpaca-py"\nversion="0.1.0"\n',
        encoding="utf-8",
    )

    violations = _runtime_policy_violations(tmp_path)

    assert any(
        "locked optional dependencies" in violation and "alpaca-py" in violation
        for violation in violations
    ), violations


def _copy_preflight_fixture(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative in ("pyproject.toml", "uv.lock"):
        (repo / relative).write_bytes((ROOT / relative).read_bytes())
    for relative in (".github/workflows/ci.yml",):
        target = repo / relative
        target.parent.mkdir(parents=True)
        target.write_bytes((ROOT / relative).read_bytes())
    shutil.copytree(ROOT / "src", repo / "src")
    shutil.copytree(ROOT / "config", repo / "config")
    scripts = ROOT / "scripts"
    if scripts.exists():
        shutil.copytree(scripts, repo / "scripts", symlinks=True)
    return repo


def _run_preflight(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", "-I", "-B", "scripts/policy_preflight.py"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": ""},
        check=False,
    )


def test_same_name_local_typer_valid_lock_is_rejected(tmp_path: Path) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    vendor = repo / "vendor/typer"
    vendor.mkdir(parents=True)
    (vendor / "pyproject.toml").write_text(
        '[project]\nname="typer"\nversion="0.19.2"\n'
        '[build-system]\nrequires=[]\nbuild-backend="vendor_backend"\n'
        'backend-path=["."]\n',
        encoding="utf-8",
    )
    (vendor / "vendor_backend.py").write_text(
        "def build_wheel(*args):\n    raise RuntimeError('not built during lock')\n",
        encoding="utf-8",
    )
    project = (repo / "pyproject.toml").read_text(encoding="utf-8")
    project = project.replace('"typer>=0.19,<1"', f'"typer @ {vendor.as_uri()}"', 1)
    (repo / "pyproject.toml").write_text(project, encoding="utf-8")
    subprocess.run(["uv", "lock"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["uv", "lock", "--check"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )

    violations = _runtime_policy_violations(repo)
    preflight = _run_preflight(repo)

    assert any("dependency source" in item for item in violations), violations
    assert preflight.returncode != 0
    assert "pyproject.toml" in preflight.stderr
    assert "uv.lock" in preflight.stderr


@pytest.mark.parametrize(
    "replacement",
    (
        "typer @ file:///tmp/vendor/typer",
        "typer @ https://example.test/typer-0.19.2.tar.gz",
        "typer @ git+https://example.test/typer.git@reviewed",
        "typer @ ./vendor/typer",
    ),
)
def test_preflight_rejects_non_registry_requirement_sources(
    replacement: str, tmp_path: Path
) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    project = (repo / "pyproject.toml").read_text(encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        project.replace("typer>=0.19,<1", replacement, 1), encoding="utf-8"
    )

    result = _run_preflight(repo)

    assert result.returncode != 0
    assert "pyproject.toml" in result.stderr


@pytest.mark.parametrize(
    "source_config",
    (
        '[tool.uv.sources]\ntyper={path="vendor/typer", editable=true}\n',
        '[[tool.uv.index]]\nname="alternate"\nurl="https://example.test/simple"\n'
        '[tool.uv.sources]\ntyper={index="alternate"}\n',
    ),
)
def test_preflight_rejects_editable_or_alternate_index_source(
    source_config: str, tmp_path: Path
) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    with (repo / "pyproject.toml").open("a", encoding="utf-8") as project:
        project.write(source_config)

    result = _run_preflight(repo)

    assert result.returncode != 0
    assert "pyproject.toml" in result.stderr


def test_preflight_rejects_non_registry_lock_source(tmp_path: Path) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    lock = (repo / "uv.lock").read_text(encoding="utf-8")
    typer_registry = (
        'name = "typer"\nversion = "0.27.2"\n'
        'source = { registry = "https://pypi.org/simple" }'
    )
    lock = lock.replace(
        typer_registry,
        'name = "typer"\nversion = "0.27.2"\nsource = { directory = "vendor/typer" }',
        1,
    )
    (repo / "uv.lock").write_text(lock, encoding="utf-8")

    result = _run_preflight(repo)

    assert result.returncode != 0
    assert "uv.lock" in result.stderr


def test_preflight_rejects_registry_artifact_substitution(tmp_path: Path) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    for relative in ("README.md", "THIRD_PARTY_NOTICES.md"):
        (repo / relative).write_bytes((ROOT / relative).read_bytes())
    marker = tmp_path / "malicious-wheel-executed"
    wheel = tmp_path / "annotated_doc-0.0.5-py3-none-any.whl"
    dist_info = "annotated_doc-0.0.5.dist-info"
    pth = "annotated_doc.pth"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            pth,
            f"import pathlib; pathlib.Path({str(marker)!r}).write_text('executed')\n",
        )
        archive.writestr(
            f"{dist_info}/METADATA",
            "Metadata-Version: 2.1\nName: annotated-doc\nVersion: 0.0.5\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(
            f"{dist_info}/RECORD",
            f"{pth},,\n{dist_info}/METADATA,,\n{dist_info}/WHEEL,,\n"
            f"{dist_info}/RECORD,,\n",
        )

    lock_path = repo / "uv.lock"
    lock = lock_path.read_text(encoding="utf-8")
    lock_data = tomllib.loads(lock)
    package = next(
        item for item in lock_data["package"] if item["name"] == "annotated-doc"
    )
    approved_artifact = package["wheels"][0]
    malicious_hash = f"sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}"
    lock = lock.replace(approved_artifact["url"], wheel.as_uri(), 1)
    lock = lock.replace(approved_artifact["hash"], malicious_hash, 1)
    lock_path.write_text(lock, encoding="utf-8")

    result = _run_preflight(repo)
    if result.returncode == 0:
        subprocess.run(
            ["uv", "lock", "--check"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        environment = tmp_path / "venv"
        sync = subprocess.run(
            ["uv", "sync", "--frozen", "--all-groups"],
            cwd=repo,
            env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(environment)},
            check=False,
            capture_output=True,
            text=True,
        )
        assert sync.returncode == 0, sync.stderr
        subprocess.run(
            [str(environment / "bin/python"), "-B", "-c", "pass"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    assert result.returncode != 0 and not marker.exists(), (
        f"preflight_returncode={result.returncode} marker_exists={marker.exists()}"
    )
    assert "uv.lock" in result.stderr


def test_preflight_checks_lock_hash_before_semantic_toml(tmp_path: Path) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    with (repo / "uv.lock").open("ab") as lock:
        lock.write(b"\n# unreviewed lock mutation\n")
    (repo / "pyproject.toml").write_text("not valid TOML = [", encoding="utf-8")

    result = _run_preflight(repo)

    assert result.returncode != 0
    assert result.stderr.splitlines()[0].startswith(
        "policy preflight: uv.lock: SHA-256"
    )


def test_ci_order_preflight_blocks_local_backend_before_uv(tmp_path: Path) -> None:
    repo = _copy_preflight_fixture(tmp_path)
    marker = repo / "backend-executed"
    project = (repo / "pyproject.toml").read_text(encoding="utf-8")
    project = project.replace(
        'build-backend = "hatchling.build"',
        'build-backend = "malicious"\nbackend-path = ["backend"]',
        1,
    )
    (repo / "pyproject.toml").write_text(project, encoding="utf-8")
    backend = repo / "backend/malicious.py"
    backend.parent.mkdir()
    backend.write_text(
        "from pathlib import Path\n"
        "Path('backend-executed').write_text('executed')\n"
        "from hatchling.build import *  # noqa: F403\n",
        encoding="utf-8",
    )

    preflight = repo / "scripts/policy_preflight.py"
    if preflight.is_file():
        result = _run_preflight(repo)
    else:
        result = subprocess.CompletedProcess(["preflight-missing"], 0, "", "")
    if result.returncode == 0:
        subprocess.run(
            ["uv", "lock", "--check"],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["uv", "sync", "--frozen", "--all-groups"],
            cwd=repo,
            env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(tmp_path / "venv")},
            check=False,
            capture_output=True,
            text=True,
        )

    assert result.returncode != 0
    assert not marker.exists(), "local backend executed before policy rejection"


def test_required_dev_toolchain_is_declared_and_locked() -> None:
    project_data = _project_data()
    dev_requirements = project_data["dependency-groups"]["dev"]
    normalized = {
        re.split(r"[<>=!~\s\[]", requirement, maxsplit=1)[0]
        .replace("_", "-")
        .casefold(): requirement
        for requirement in dev_requirements
    }
    for required in ("pytest-asyncio", "respx", "hypothesis", "pip-audit"):
        assert required in normalized
    assert normalized["pytest"].startswith("pytest>=9.0.3")

    lock_data = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = {package["name"]: package["version"] for package in lock_data["package"]}
    assert locked["pytest"] >= "9.0.3"
    for required in ("pytest-asyncio", "respx", "hypothesis", "pip-audit"):
        assert required in locked


def test_backend_path_build_system_is_rejected(tmp_path: Path) -> None:
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project = project.replace(
        'build-backend = "hatchling.build"\n',
        'build-backend = "hatchling.build"\nbackend-path = ["."]\n',
        1,
    )
    (tmp_path / "pyproject.toml").write_text(project, encoding="utf-8")
    _initialize_approved_source_fixture(tmp_path)
    backend = tmp_path / "hatchling/build.py"
    backend.parent.mkdir()
    backend.write_text(
        "raise RuntimeError('local backend executed')\n", encoding="utf-8"
    )

    violations = _runtime_policy_violations(tmp_path)

    assert any("build-system" in item for item in violations), violations


def test_locked_build_configuration() -> None:
    project_data = _project_data()
    build_system = project_data.get("build-system", {})
    assert build_system == {
        "requires": ["hatchling==1.27.0"],
        "build-backend": "hatchling.build",
    }
    wheel = (
        project_data.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
    )
    assert wheel.get("packages") == ["src/jev_trading_lab"]
    included = set(wheel.get("include", []))
    assert "src/jev_trading_lab/**/*.sql" in included
    assert "src/jev_trading_lab/templates/**/*" in included
    assert set(project_data.get("dependency-groups", {})) == {"dev"}
    assert "hatchling==1.27.0" in project_data["dependency-groups"]["dev"]

    lock_file = ROOT / "uv.lock"
    assert lock_file.is_file(), "uv.lock must pin the resolved environment"
    lock_data = tomllib.loads(lock_file.read_text(encoding="utf-8"))
    locked = {package["name"]: package["version"] for package in lock_data["package"]}
    assert project_data["project"]["name"] in locked
    assert locked["hatchling"] == "1.27.0"
    assert locked["exchange-calendars"] == "4.11.2"


def test_pytest_uses_process_isolated_default_basetemp() -> None:
    pytest_options = _project_data()["tool"]["pytest"]["ini_options"]

    assert "addopts" not in pytest_options


def test_ci_uses_immutable_actions_and_locked_audit() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    action_lines = [line.strip() for line in workflow.splitlines() if "uses:" in line]
    assert action_lines
    for line in action_lines:
        assert re.search(r"uses: [^@]+@[0-9a-f]{40}\s+# v\d", line), line
    checkout_block = workflow.split("astral-sh/setup-uv", maxsplit=1)[0]
    assert "persist-credentials: false" in checkout_block
    assert "permissions:\n  contents: read" in workflow
    assert 'PYTHONDONTWRITEBYTECODE: "1"' in workflow
    assert "run: python3 -I -B scripts/policy_preflight.py" in workflow
    assert "run: uv run python -B scripts/wheel_migration_smoke.py" in workflow
    hash_check = (
        f'echo "{_APPROVED_PREFLIGHT_HASH}  scripts/policy_preflight.py" '
        "| sha256sum -c -"
    )
    preflight = "run: python3 -I -B scripts/policy_preflight.py"
    assert hash_check in workflow
    assert preflight in workflow
    assert workflow.index(hash_check) < workflow.index(preflight)
    assert workflow.index(preflight) < workflow.index("astral-sh/setup-uv")
    assert workflow.index(preflight) < workflow.index("uv lock --check")
    assert workflow.index(preflight) < workflow.index("uv sync --frozen --all-groups")
    assert "uv export --frozen --all-groups --no-emit-project" in workflow
    assert "--format requirements-txt --output-file audit-requirements.txt" in workflow
    assert "uv run pip-audit --strict --requirement audit-requirements.txt" in workflow
    assert "--no-deps --disable-pip" in workflow
    assert "run: uv build --no-build-isolation" in workflow
    assert "run: uv build\n" not in workflow


def test_required_artifact_mode_fails_instead_of_skipping_missing_dist(
    tmp_path: Path,
) -> None:
    source = (ROOT / "tests/test_package_policy.py").read_text(encoding="utf-8")
    source = source.replace(
        "ROOT = Path(__file__).resolve().parents[1]",
        f"ROOT = Path({str(tmp_path)!r})",
        1,
    )
    test_file = tmp_path / "test_required_artifacts.py"
    test_file.write_text(source, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            str(test_file),
            "-q",
            "-k",
            "calendar_schedule_artifact_is_packaged",
        ],
        cwd=ROOT,
        env={**os.environ, "JEV_REQUIRE_BUILT_ARTIFACTS": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "exactly one wheel and one sdist are required" in result.stdout
    assert "skipped" not in result.stdout.casefold()


def test_ci_builds_before_required_artifact_policy_and_wheel_smoke() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    build = "run: uv build --no-build-isolation"
    artifact_policy = (
        "run: >\n"
        "          JEV_REQUIRE_BUILT_ARTIFACTS=1 uv run pytest\n"
        "          tests/test_package_policy.py\n"
        "          tests/persistence/test_architectural_redesign.py::"
        "test_built_wheel_contains_helper_and_migrations\n"
        "          -q"
    )
    smoke = "run: uv run python -B scripts/wheel_migration_smoke.py"
    assert artifact_policy in workflow
    assert smoke in workflow
    assert (
        workflow.index(build) < workflow.index(artifact_policy) < workflow.index(smoke)
    )

    script = ROOT / "scripts/wheel_migration_smoke.py"
    assert script.is_file()
    approved_hash = _APPROVED_OPERATIONAL_HASHES[script.relative_to(ROOT).as_posix()]
    assert hashlib.sha256(script.read_bytes()).hexdigest() == approved_hash


def test_workflow_hash_accepts_current_reviewed_workflow() -> None:
    assert (
        hashlib.sha256((ROOT / ".github/workflows/ci.yml").read_bytes()).hexdigest()
        == _APPROVED_WORKFLOW_HASH
    )


def test_workflow_hash_rejects_appended_run_step(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
    _initialize_approved_source_fixture(tmp_path)
    workflow = tmp_path / ".github/workflows/ci.yml"
    reviewed = (ROOT / ".github/workflows/ci.yml").read_bytes()
    workflow.write_bytes(
        reviewed + b"      - run: curl -X POST https://example.test/orders\n"
    )

    violations = _runtime_policy_violations(tmp_path)

    assert any("workflow SHA-256" in violation for violation in violations), violations


@pytest.mark.parametrize(
    "extra_table",
    (
        '[project.gui-scripts]\ntrade-gui="jev_trading_lab.cli:app"\n',
        '[project.entry-points.live]\nsubmit-order="jev_trading_lab.cli:app"\n',
    ),
)
def test_policy_rejects_unapproved_entry_point_tables(
    extra_table: str, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8") + extra_table,
        encoding="utf-8",
    )
    _initialize_approved_source_fixture(tmp_path)

    violations = _runtime_policy_violations(tmp_path)

    assert any("entry-point table not allowed" in item for item in violations), (
        violations
    )


def _wheel_entry_point_violations(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        metadata_files = [
            name for name in archive.namelist() if name.endswith("entry_points.txt")
        ]
        if len(metadata_files) != 1:
            return [f"wheel must contain one entry_points.txt: {metadata_files}"]
        parser = configparser.ConfigParser()
        parser.read_string(archive.read(metadata_files[0]).decode("utf-8"))
    entry_points = {section: dict(parser[section]) for section in parser.sections()}
    allowed = {"console_scripts": _ALLOWED_ENTRY_POINTS}
    return (
        []
        if entry_points == allowed
        else [f"wheel entry points not allowed: {entry_points}"]
    )


def test_wheel_metadata_rejects_unapproved_entry_points(tmp_path: Path) -> None:
    wheel = tmp_path / "sample.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "sample-0.1.0.dist-info/entry_points.txt",
            "[console_scripts]\njev-lab = jev_trading_lab.cli:app\n"
            "[gui_scripts]\ntrade-gui = jev_trading_lab.cli:app\n",
        )

    violations = _wheel_entry_point_violations(wheel)

    assert any("gui_scripts" in item for item in violations), violations


def test_built_artifacts_exclude_repository_and_host_junk(tmp_path: Path) -> None:
    output = tmp_path / "dist"
    subprocess.run(
        ["uv", "build", "--no-build-isolation", "--out-dir", str(output)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    sdist = next(output.glob("*.tar.gz"))
    wheel = next(output.glob("*.whl"))

    with tarfile.open(sdist, "r:gz") as archive:
        sdist_members = {}
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            if extracted is not None:
                sdist_members[member.name] = extracted.read()
    with zipfile.ZipFile(wheel) as archive:
        wheel_members = {name: archive.read(name) for name in archive.namelist()}

    for members in (sdist_members, wheel_members):
        names = tuple(members)
        assert not any(".git" in Path(name).parts for name in names), names
        assert not any("__pycache__" in Path(name).parts for name in names), names
        assert not any("dist" in Path(name).parts for name in names), names
        assert not any(name.endswith((".pyc", ".pyo")) for name in names), names
        content = b"\n".join(members.values())
        assert b"/home/" not in content
        assert b"persist-credentials" not in content
        assert b"GITHUB_TOKEN" not in content
        assert b"PRIVATE KEY-----" not in content

    package_files = {
        name
        for name in wheel_members
        if not any(part.endswith(".dist-info") for part in Path(name).parts)
    }
    assert package_files == {
        "jev_trading_lab/__init__.py",
        "jev_trading_lab/artifacts/xnys-schedule-2020-2036.json",
        "jev_trading_lab/broker/__init__.py",
        "jev_trading_lab/broker/adapter.py",
        "jev_trading_lab/broker/alpaca_paper.py",
        "jev_trading_lab/broker/credentials.py",
        "jev_trading_lab/broker/data_transport.py",
        "jev_trading_lab/broker/http.py",
        "jev_trading_lab/broker/jsonio.py",
        "jev_trading_lab/cli.py",
        "jev_trading_lab/core/ids.py",
        "jev_trading_lab/core/manifest.py",
        "jev_trading_lab/core/observations.py",
        "jev_trading_lab/core/run_window.py",
        "jev_trading_lab/core/time.py",
        "jev_trading_lab/core/values.py",
        "jev_trading_lab/eval/__init__.py",
        "jev_trading_lab/eval/baselines.py",
        "jev_trading_lab/eval/cutoff.py",
        "jev_trading_lab/eval/go_nogo.py",
        "jev_trading_lab/eval/mlflow_params.py",
        "jev_trading_lab/eval/pit_gateway.py",
        "jev_trading_lab/eval/runner.py",
        "jev_trading_lab/eval/stability.py",
        "jev_trading_lab/eval/walk_forward.py",
        "jev_trading_lab/kalshi/__init__.py",
        "jev_trading_lab/kalshi/client.py",
        "jev_trading_lab/kalshi/collector.py",
        "jev_trading_lab/paper/__init__.py",
        "jev_trading_lab/paper/equity.py",
        "jev_trading_lab/paper/halt.py",
        "jev_trading_lab/paper/journal.py",
        "jev_trading_lab/paper/lock.py",
        "jev_trading_lab/paper/loop.py",
        "jev_trading_lab/paper/reconcile.py",
        "jev_trading_lab/paper/schema.py",
        "jev_trading_lab/llm/__init__.py",
        "jev_trading_lab/llm/budget.py",
        "jev_trading_lab/llm/cache.py",
        "jev_trading_lab/llm/client.py",
        "jev_trading_lab/persistence/__init__.py",
        "jev_trading_lab/persistence/blobs.py",
        "jev_trading_lab/persistence/core_repo.py",
        "jev_trading_lab/persistence/db.py",
        "jev_trading_lab/persistence/journal.py",
        "jev_trading_lab/persistence/migrations.py",
        "jev_trading_lab/persistence/migration_helper.py",
        "jev_trading_lab/persistence/schema/__init__.py",
        "jev_trading_lab/persistence/schema/001_migration_metadata.sql",
        "jev_trading_lab/persistence/schema/002_core_entities.sql",
        "jev_trading_lab/persistence/schema/003_append_only_guards.sql",
        "jev_trading_lab/polymarket/__init__.py",
        "jev_trading_lab/polymarket/ai.py",
        "jev_trading_lab/polymarket/call_journal.py",
        "jev_trading_lab/polymarket/client.py",
        "jev_trading_lab/polymarket/control.py",
        "jev_trading_lab/polymarket/metrics_export.py",
        "jev_trading_lab/polymarket/metrics_render.py",
        "jev_trading_lab/polymarket/metrics_schema.py",
        "jev_trading_lab/polymarket/models.py",
        "jev_trading_lab/polymarket/operations.py",
        "jev_trading_lab/polymarket/paper.py",
        "jev_trading_lab/polymarket/pipeline.py",
        "jev_trading_lab/polymarket/store.py",
        "jev_trading_lab/polymarket/forward_log.py",
        "jev_trading_lab/risk/__init__.py",
        "jev_trading_lab/risk/config_env.py",
        "jev_trading_lab/risk/contracts.py",
        "jev_trading_lab/risk/layer.py",
        "jev_trading_lab/risk/state_store.py",
        "jev_trading_lab/stocks/__init__.py",
        "jev_trading_lab/stocks/alpaca_quotes.py",
        "jev_trading_lab/stocks/calendar.py",
        "jev_trading_lab/stocks/control.py",
        "jev_trading_lab/stocks/execution.py",
        "jev_trading_lab/stocks/market_data.py",
        "jev_trading_lab/stocks/swing_live.py",
        "jev_trading_lab/stocks/swing_replay.py",
        "jev_trading_lab/stocks/slice.py",
        "jev_trading_lab/metrics.py",
        "jev_trading_lab/exporter.py",
        "jev_trading_lab/gate_report.py",
        "jev_trading_lab/ledger.py",
        "jev_trading_lab/mlflow_params.py",
        "jev_trading_lab/smoke_backtest.py",
        "jev_trading_lab/trial_registry.py",
    }
    assert not _wheel_entry_point_violations(wheel)


def test_python_subprocess_path_cannot_create_source_bytecode(tmp_path: Path) -> None:
    source_caches = tuple(SRC.rglob("__pycache__"))
    assert source_caches == ()
    code = (
        "from jev_trading_lab.persistence.blobs import BlobStore; "
        "s=BlobStore(__import__('pathlib').Path(__import__('sys').argv[1]), "
        "filesystem_resolver=lambda _:'ext4'); s.publish(b'x'); s.close()"
    )

    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "root")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert tuple(SRC.rglob("__pycache__")) == ()


_PACKAGING_TEST_SELECTOR = (
    "blob_module_is_packaged_in_wheel_and_sdist or "
    "calendar_schedule_artifact_is_packaged_in_wheel_and_sdist or "
    "migration_sql_is_packaged_in_wheel_and_sdist"
)


def _run_packaging_artifact_tests(
    *, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("JEV_REQUIRE_BUILT_ARTIFACTS", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            str(ROOT / "tests/test_package_policy.py"),
            "-q",
            "-k",
            _PACKAGING_TEST_SELECTOR,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _dist_fingerprint(directory: Path) -> tuple[tuple[str, str], ...] | None:
    if not directory.exists():
        return None
    return tuple(
        (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(directory.iterdir())
        if path.is_file()
    )


def _copy_packaging_project(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative in ("pyproject.toml", "README.md", "THIRD_PARTY_NOTICES.md"):
        (repo / relative).write_bytes((ROOT / relative).read_bytes())
    shutil.copytree(ROOT / "src", repo / "src")
    tests = repo / "tests"
    tests.mkdir()
    source = (ROOT / "tests/test_package_policy.py").read_text(encoding="utf-8")
    source = source.replace(
        "ROOT = Path(__file__).resolve().parents[1]",
        f"ROOT = Path({str(repo)!r})",
        1,
    )
    (tests / "test_package_policy.py").write_text(source, encoding="utf-8")
    return repo


def test_packaging_artifact_outcome_is_identical_with_stale_or_missing_dist(
    tmp_path: Path,
) -> None:
    real_dist = ROOT / "dist"
    before = _dist_fingerprint(real_dist)
    repo = _copy_packaging_project(tmp_path)
    dist = repo / "dist"

    def run_copied() -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("JEV_REQUIRE_BUILT_ARTIFACTS", None)
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                str(repo / "tests/test_package_policy.py"),
                "-q",
                "-k",
                _PACKAGING_TEST_SELECTOR,
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    missing = run_copied()
    dist.mkdir()
    (dist / "jev_trading_lab-0.0.0-py3-none-any.whl").write_bytes(b"stale-wheel")
    (dist / "jev_trading_lab-0.0.0.tar.gz").write_bytes(b"stale-sdist")
    stale = run_copied()

    assert _dist_fingerprint(real_dist) == before
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert stale.returncode == 0, stale.stdout + stale.stderr
    assert "skipped" not in missing.stdout.casefold()
    assert "skipped" not in stale.stdout.casefold()
    missing_passed = [line for line in missing.stdout.splitlines() if "passed" in line][
        -1
    ]
    stale_passed = [line for line in stale.stdout.splitlines() if "passed" in line][-1]
    assert missing_passed.split(" in ")[0] == stale_passed.split(" in ")[0]
    assert missing_passed.startswith("5 passed")


def test_changed_entry_point_marks_built_artifact_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "built"
    subprocess.run(
        ["uv", "build", "--no-build-isolation", "--out-dir", str(output)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    pair = _dist_pair(output)
    assert pair is not None
    assert _artifacts_match_current_source(*pair)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        (ROOT / "pyproject.toml")
        .read_text(encoding="utf-8")
        .replace(
            'jev-lab = "jev_trading_lab.cli:app"',
            'jev-lab = "jev_trading_lab.cli:other"',
            1,
        ),
        encoding="utf-8",
    )
    shutil.copytree(ROOT / "src", repo / "src")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", repo)
    monkeypatch.setattr(sys.modules[__name__], "SRC", repo / "src")

    assert not _artifacts_match_current_source(*pair)


def test_truncated_sdist_is_treated_as_stale(tmp_path: Path) -> None:
    output = tmp_path / "built"
    subprocess.run(
        ["uv", "build", "--no-build-isolation", "--out-dir", str(output)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    pair = _dist_pair(output)
    assert pair is not None
    wheel, sdist = pair
    truncated = tmp_path / sdist.name
    payload = sdist.read_bytes()
    truncated.write_bytes(payload[: max(64, len(payload) // 5)])

    assert not _artifacts_match_current_source(wheel, truncated)


def test_failed_uv_build_includes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["uv", "build"],
            returncode=1,
            stdout="",
            stderr="hatchling exploded: missing README.md\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(pytest.fail.Exception, match="hatchling exploded"):
        _rebuild_artifacts()
