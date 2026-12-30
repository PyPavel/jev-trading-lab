#!/usr/bin/env python3
"""Fail closed on reviewed Task 1 surfaces before dependency tooling executes."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).absolute().parent.parent
SCRIPT = ROOT / "scripts/policy_preflight.py"
EXPECTED_LOCK_HASH = "a9410aa1f08bad6e9121401f6b13be732398e292f18ae80de74168f8ec2128f1"
PYPI_SOURCE = {"registry": "https://pypi.org/simple"}
EXPECTED_SOURCE_DIRS = frozenset(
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
EXPECTED_CONFIG_DIRS = frozenset({"config"})
EXPECTED_CONFIG_HASHES = {
    "config/phase1.example.json": (
        "47d7f1ac558d13c8153b2f2b4e68d42cfee638407680707822ff80a43de13fad"
    )
}
EXPECTED_OPERATIONAL_HASHES = {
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
        "270440eabab03e0de4caffd8bb528c48fc04d11ef6ba0c4568b2dc5f3192ec2c"
    ),
}
EXPECTED_SOURCE_HASHES = {
    "src/jev_trading_lab/artifacts/xnys-schedule-2020-2036.json": (
        "ade5009ba938836a5d17e298b0e704fc3635b8b1eef329ba4b43cba5c40fc978"
    ),
    "src/jev_trading_lab/__init__.py": (
        "583ff05fc923ac30ef5cd0e9c44271e53746a65e312f53f112ec1b49e827647b"
    ),
    "src/jev_trading_lab/cli.py": (
        "1d68ed758b5e19dc20259dd48c6a9ad24a61fe3c7d5eab83e9ffa0495ae852f5"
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
        "d9ecd21cc904cb33c7029b84e4e9e4d552c862af4487f1835530914f4880bbde"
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
EXPECTED_PROJECT = {
    "name": "jev-trading-lab",
    "version": "0.1.0",
    "description": "Paper-only evidence-first market research lab",
    "readme": "README.md",
    "requires-python": ">=3.12,<3.13",
    "dependencies": [
        "cryptography>=43,<51",
        "exchange-calendars==4.11.2",
        "prometheus-client>=0.21,<1",
        "psycopg2-binary>=2.9,<3",
        "pydantic>=2.12,<3",
        "typer>=0.19,<1",
    ],
    "classifiers": [
        "Development Status :: 2 - Pre-Alpha",
        "Intended Audience :: Science/Research",
        "Programming Language :: Python :: 3.12",
    ],
    "scripts": {"jev-lab": "jev_trading_lab.cli:app"},
}
EXPECTED_DEPENDENCY_GROUPS = {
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
EXPECTED_TOOL = {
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
EXPECTED_PROJECT_PACKAGE = {
    "name": "jev-trading-lab",
    "version": "0.1.0",
    "source": {"editable": "."},
    "dependencies": [
        {"name": "cryptography"},
        {"name": "exchange-calendars"},
        {"name": "prometheus-client"},
        {"name": "psycopg2-binary"},
        {"name": "pydantic"},
        {"name": "typer"},
    ],
    "dev-dependencies": {
        "dev": [
            {"name": "hatchling"},
            {"name": "hypothesis"},
            {"name": "mlflow"},
            {"name": "mypy"},
            {"name": "pip-audit"},
            {"name": "pytest"},
            {"name": "pytest-asyncio"},
            {"name": "respx"},
            {"name": "ruff"},
        ]
    },
    "metadata": {
        "requires-dist": [
            {"name": "cryptography", "specifier": ">=43,<51"},
            {"name": "exchange-calendars", "specifier": "==4.11.2"},
            {"name": "prometheus-client", "specifier": ">=0.21,<1"},
            {"name": "psycopg2-binary", "specifier": ">=2.9,<3"},
            {"name": "pydantic", "specifier": ">=2.12,<3"},
            {"name": "typer", "specifier": ">=0.19,<1"},
        ],
        "requires-dev": {
            "dev": [
                {"name": "hatchling", "specifier": "==1.27.0"},
                {"name": "hypothesis", "specifier": ">=6.140,<7"},
                {"name": "mlflow", "specifier": ">=3.18,<4"},
                {"name": "mypy", "specifier": ">=1.18,<2"},
                {"name": "pip-audit", "specifier": ">=2.9,<3"},
                {"name": "pytest", "specifier": ">=9.0.3,<10"},
                {"name": "pytest-asyncio", "specifier": ">=1.2,<2"},
                {"name": "respx", "specifier": ">=0.22,<1"},
                {"name": "ruff", "specifier": ">=0.13,<1"},
            ]
        },
    },
}


def _workflow_bytes(script_hash: str) -> bytes:
    return f'''name: CI

on:
  push:
  pull_request:

permissions:
  contents: read

env:
  PYTHONDONTWRITEBYTECODE: "1"

jobs:
  secret-scan-negative-control:
    runs-on: ubuntu-latest
    steps:
      # Negative control for the gitleaks gate. Checks out the repo, copies it
      # (with .gitleaksignore and any gitleaks config) into temp dirs, commits a
      # runtime-generated fake token in one copy, and runs the SAME gate script
      # as the quality job. The clean copy must pass and the planted copy must
      # fail on the planted commit. No secret-looking literal is committed.
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - name: Gate must fail on a runtime-generated fake secret committed to a copy
        run: bash scripts/gitleaks_gate.sh --negative-control
  quality:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - name: Verify policy preflight
        run: echo "{script_hash}  scripts/policy_preflight.py" | sha256sum -c -
      - name: Run policy preflight before dependency tooling
        run: python3 -I -B scripts/policy_preflight.py
      - uses: astral-sh/setup-uv@d0d8abe699bfb85fec6de9f7adb5ae17292296ff # v6
        with:
          version: "0.11.7"
      # Full-history secret scan with the same digest-pinned image the negative
      # control uses (scripts/gitleaks_gate.sh).
      - name: Gitleaks secret gate (full git history)
        run: bash scripts/gitleaks_gate.sh
      - run: uv python install 3.12
      - run: uv lock --check
      - run: uv sync --frozen --all-groups
      - run: uv run pytest -q
      - run: uv run ruff check .
      - run: uv run ruff format --check .
      - run: uv run mypy src
      - run: >
          uv export --frozen --all-groups --no-emit-project
          --format requirements-txt --output-file audit-requirements.txt
      # TODO: remove once pillow > 13.0.0 with CVE-2026-137940 fix is on PyPI
      - run: >
          uv run pip-audit --strict --requirement audit-requirements.txt
          --no-deps --disable-pip --ignore-vuln CVE-2026-137940
      - run: uv build --no-build-isolation
      - run: >
          JEV_REQUIRE_BUILT_ARTIFACTS=1 uv run pytest
          tests/test_package_policy.py
          tests/persistence/test_architectural_redesign.py::test_built_wheel_contains_helper_and_migrations
          -q
      - run: uv run python -B scripts/wheel_migration_smoke.py
      - run: JEV_PAPER_COMPOSE_START=1 bash scripts/paper_compose_smoke.sh
      # Clean-wheel render smoke becomes mandatory when those resources exist.
  trial-registry:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: postgres:16
        env:
          POSTGRES_HOST_AUTH_METHOD: trust
          POSTGRES_USER: postgres
        ports:
          - 5432:5432
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 10s
          --health-timeout 5s
          --health-retries 5
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - name: Verify policy preflight
        run: echo "{script_hash}  scripts/policy_preflight.py" | sha256sum -c -
      - name: Run policy preflight before dependency tooling
        run: python3 -I -B scripts/policy_preflight.py
      - uses: astral-sh/setup-uv@d0d8abe699bfb85fec6de9f7adb5ae17292296ff # v6
        with:
          version: "0.11.7"
      - run: sudo apt-get update
      - run: sudo apt-get install -y postgresql-client
      - run: uv python install 3.12
      - run: uv sync --frozen --all-groups
      - name: Run trial registry guards against Postgres
        run: >
          TRADER_PG_DSN=postgresql://postgres@127.0.0.1:5432/postgres
          uv run pytest tests/trial_registry/test_postgres_guards.py
          tests/metrics/test_smoke_backtest.py
          tests/risk/test_state_store.py
          tests/paper/test_postgres_journal.py
          tests/paper/test_postgres_e2e.py
          tests/paper/test_postgres_schema.py
          tests/paper/test_postgres_lock.py
          tests/paper/test_lifecycle_guard.py -q
  prometheus-rules:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          persist-credentials: false
      - name: Verify policy preflight
        run: echo "{script_hash}  scripts/policy_preflight.py" | sha256sum -c -
      - name: Run policy preflight before dependency tooling
        run: python3 -I -B scripts/policy_preflight.py
      - uses: astral-sh/setup-uv@d0d8abe699bfb85fec6de9f7adb5ae17292296ff # v6
        with:
          version: "0.11.7"
      - run: uv python install 3.12
      - run: uv lock --check
      - run: uv sync --frozen --all-groups
      # Same digest-pinned image as the compose prometheus service, so promtool
      # and the running Prometheus are the same version. No downloads.
      - name: promtool check config
        run: >
          docker run --rm --entrypoint promtool
          -v "$PWD/deploy/prometheus:/etc/prometheus:ro"
          prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996
          check config /etc/prometheus/prometheus.yml
      - name: promtool check rules
        run: >
          docker run --rm --entrypoint promtool
          -v "$PWD/deploy/prometheus:/etc/prometheus:ro"
          prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996
          check rules /etc/prometheus/rules/trial_registry.yml
      - name: promtool test rules
        run: >
          docker run --rm --entrypoint promtool
          -v "$PWD/deploy/prometheus:/etc/prometheus:ro"
          prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996
          test rules /etc/prometheus/tests/trial_registry_test.yml
      - name: Prometheus rule severity labels
        run: uv run python -B scripts/check_prometheus_rule_severity.py
      - name: Severity gate must reject a planted bad-severity fixture
        run: >
          uv run python -B scripts/check_prometheus_rule_severity.py
          --negative-control
'''.encode()


def _read_toml(relative: str, violations: list[str]) -> dict[str, Any]:
    path = ROOT / relative
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        violations.append(f"{relative}: unreadable or invalid UTF-8 TOML: {error}")
        return {}


def _check_pyproject(violations: list[str]) -> None:
    data = _read_toml("pyproject.toml", violations)
    expected = {
        "build-system": {
            "requires": ["hatchling==1.27.0"],
            "build-backend": "hatchling.build",
        },
        "project": EXPECTED_PROJECT,
        "dependency-groups": EXPECTED_DEPENDENCY_GROUPS,
        "tool": EXPECTED_TOOL,
    }
    if data != expected:
        violations.append(
            "pyproject.toml: content differs from exact approved build, dependency, "
            "entry-point, and tool contract"
        )


def _check_lock(violations: list[str]) -> None:
    lock_path = ROOT / "uv.lock"
    try:
        lock_content = lock_path.read_bytes()
    except OSError as error:
        violations.append(f"uv.lock: unreadable: {error}")
        return
    if hashlib.sha256(lock_content).hexdigest() != EXPECTED_LOCK_HASH:
        violations.append(
            "uv.lock: SHA-256 does not match exact reviewed dependency lock"
        )
        return
    try:
        data = tomllib.loads(lock_content.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        violations.append(f"uv.lock: unreadable or invalid UTF-8 TOML: {error}")
        return
    packages = data.get("package")
    if not isinstance(packages, list):
        violations.append("uv.lock: package list is missing")
        return
    project_packages = [
        package
        for package in packages
        if isinstance(package, dict) and package.get("name") == "jev-trading-lab"
    ]
    if project_packages != [EXPECTED_PROJECT_PACKAGE]:
        violations.append(
            "uv.lock: direct project requirements differ from exact approved "
            "representation"
        )
    for package in packages:
        if not isinstance(package, dict):
            violations.append("uv.lock: package entry is not a table")
            continue
        name = package.get("name", "<unknown>")
        if name == "jev-trading-lab":
            continue
        if package.get("source") != PYPI_SOURCE:
            violations.append(
                f"uv.lock: third-party package {name!r} has unapproved "
                "dependency source"
            )


def _walk_exact_tree(
    root_name: str,
    allowed_dirs: set[str] | frozenset[str],
    allowed_hashes: dict[str, str],
    violations: list[str],
) -> None:
    expected = set(allowed_dirs) | set(allowed_hashes)
    seen: set[str] = set()
    pending = [ROOT / root_name]
    while pending:
        path = pending.pop()
        try:
            relative = path.relative_to(ROOT).as_posix()
            metadata = path.lstat()
        except (OSError, ValueError) as error:
            violations.append(f"{path}: approved tree path is unreadable: {error}")
            continue
        seen.add(relative)
        if stat.S_ISLNK(metadata.st_mode):
            violations.append(f"{relative}: symlink is not approved")
        elif stat.S_ISDIR(metadata.st_mode):
            if relative not in allowed_dirs:
                violations.append(f"{relative}: directory is not approved")
            if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                violations.append(f"{relative}: directory is unreadable")
                continue
            try:
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
            except OSError as error:
                violations.append(f"{relative}: directory is unreadable: {error}")
        elif stat.S_ISREG(metadata.st_mode):
            approved_hash = allowed_hashes.get(relative)
            if approved_hash is None:
                violations.append(f"{relative}: file is not approved")
                continue
            if not metadata.st_mode & (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH):
                violations.append(f"{relative}: file is unreadable")
                continue
            try:
                content = path.read_bytes()
                content.decode("utf-8")
            except (OSError, UnicodeError) as error:
                violations.append(f"{relative}: file is not readable UTF-8: {error}")
                continue
            if hashlib.sha256(content).hexdigest() != approved_hash:
                violations.append(
                    f"{relative}: SHA-256 does not match approved content"
                )
        else:
            violations.append(f"{relative}: special file is not approved")
    for relative in sorted(expected - seen):
        violations.append(f"{relative}: approved path is missing")


def _check_workflow_and_trees(violations: list[str]) -> None:
    try:
        script_hash = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    except OSError as error:
        violations.append(f"scripts/policy_preflight.py: unreadable: {error}")
        return
    workflow = ROOT / ".github/workflows/ci.yml"
    try:
        workflow_content = workflow.read_bytes()
    except OSError as error:
        violations.append(f".github/workflows/ci.yml: unreadable: {error}")
    else:
        expected_workflow = _workflow_bytes(script_hash)
        if workflow_content != expected_workflow:
            expected_hash = hashlib.sha256(expected_workflow).hexdigest()
            violations.append(
                ".github/workflows/ci.yml: content/SHA-256 differs from exact "
                f"approved workflow ({expected_hash})"
            )
    _walk_exact_tree("src", EXPECTED_SOURCE_DIRS, EXPECTED_SOURCE_HASHES, violations)
    _walk_exact_tree("config", EXPECTED_CONFIG_DIRS, EXPECTED_CONFIG_HASHES, violations)
    _walk_exact_tree(
        "scripts",
        {"scripts"},
        {
            "scripts/policy_preflight.py": script_hash,
            **EXPECTED_OPERATIONAL_HASHES,
        },
        violations,
    )
    ops = ROOT / "ops"
    try:
        ops.lstat()
    except FileNotFoundError:
        pass
    except OSError as error:
        violations.append(f"ops: operational path is unreadable: {error}")
    else:
        violations.append("ops: operational path is not approved")


def main() -> int:
    violations: list[str] = []
    _check_lock(violations)
    _check_pyproject(violations)
    _check_workflow_and_trees(violations)
    if violations:
        for violation in violations:
            print(f"policy preflight: {violation}", file=sys.stderr)
        return 1
    print("Policy preflight passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
