"""Collector pass: pagination, append-only storage, metrics, timestamps."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.exporter import COLLECTOR_REASONS, MetricsExporter
from jev_trading_lab.kalshi.client import (
    HttpRequest,
    HttpResponse,
    KalshiDemoClient,
    load_credentials,
)
from jev_trading_lab.kalshi.collector import (
    SnapshotStore,
    _page_cap,
    collect_markets,
    read_snapshots,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kalshi"
WRITE_TIME = datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC)


class ScriptedTransport:
    def __init__(self, bodies: list[bytes | BaseException]) -> None:
        self.bodies = list(bodies)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        item = self.bodies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=item,
            retrieved_at=WRITE_TIME,
        )


def _client(
    demo_key_files: tuple[Path, Path], transport: ScriptedTransport
) -> KalshiDemoClient:
    return KalshiDemoClient(
        load_credentials(),
        transport=transport,
        sleep_fn=lambda _delay: None,
        now_fn=lambda: WRITE_TIME,
    )


def test_collect_paginates_and_appends(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport(
        [
            (FIXTURES / "markets_page1.json").read_bytes(),
            (FIXTURES / "markets_page2.json").read_bytes(),
        ]
    )
    store_path = tmp_path / "kalshi.jsonl"
    exporter = MetricsExporter()
    snapshots = collect_markets(
        _client(demo_key_files, transport),
        store_path=store_path,
        write_time=WRITE_TIME,
        exporter=exporter,
        series_ticker="KXPAGE",
        limit=100,
    )
    assert [row.ticker for row in snapshots] == ["KXPAGE-A", "KXPAGE-B"]
    stored = read_snapshots(store_path)
    assert [row["ticker"] for row in stored] == ["KXPAGE-A", "KXPAGE-B"]
    assert "cursor=cursor-page-2" in transport.requests[1].url
    text = exporter.render()
    assert 'trader_collector_last_success_timestamp_seconds{venue="kalshi"}' in text
    match = [
        line
        for line in text.splitlines()
        if line.startswith(
            'trader_collector_last_success_timestamp_seconds{venue="kalshi"}'
        )
    ]
    assert match
    assert float(match[0].split()[-1]) == float(int(WRITE_TIME.timestamp()))


def test_empty_market_list_is_success_without_invented_rows(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport([(FIXTURES / "markets_empty.json").read_bytes()])
    store_path = tmp_path / "kalshi.jsonl"
    snapshots = collect_markets(
        _client(demo_key_files, transport),
        store_path=store_path,
        write_time=WRITE_TIME,
        event_ticker="KXTEST-26JAN10",
    )
    assert snapshots == ()
    assert store_path.exists()
    assert read_snapshots(store_path) == ()


def test_append_only_storage_never_rewrites(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    store_path = tmp_path / "kalshi.jsonl"
    first = ScriptedTransport([(FIXTURES / "markets_normal.json").read_bytes()])
    collect_markets(
        _client(demo_key_files, first),
        store_path=store_path,
        write_time=WRITE_TIME,
        series_ticker="KXTEST",
    )
    original = store_path.read_bytes()
    second = ScriptedTransport([(FIXTURES / "markets_one_sided.json").read_bytes()])
    collect_markets(
        _client(demo_key_files, second),
        store_path=store_path,
        write_time=WRITE_TIME,
        series_ticker="KXONE",
    )
    updated = store_path.read_bytes()
    assert updated.startswith(original)
    assert updated != original
    rows = read_snapshots(store_path)
    assert [row["ticker"] for row in rows] == [
        "KXTEST-26JAN10-T50",
        "KXONE-26JAN10-T50",
    ]


def test_parse_failure_records_bounded_metric_and_does_not_fill_gaps(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport([(FIXTURES / "markets_missing_ts.json").read_bytes()])
    store_path = tmp_path / "kalshi.jsonl"
    exporter = MetricsExporter()
    with pytest.raises(ValueError):
        collect_markets(
            _client(demo_key_files, transport),
            store_path=store_path,
            write_time=WRITE_TIME,
            exporter=exporter,
            series_ticker="KXMISS",
        )
    assert not store_path.exists() or read_snapshots(store_path) == ()
    text = exporter.render()
    assert 'trader_collector_errors_total{reason="parse",venue="kalshi"} 1.0' in text
    assert "parse" in COLLECTOR_REASONS


def test_store_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.jsonl"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    with pytest.raises(OSError):
        SnapshotStore(link)


def test_collect_requires_series_or_event_scope(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport([(FIXTURES / "markets_empty.json").read_bytes()])
    store_path = tmp_path / "kalshi.jsonl"
    with pytest.raises(ValueError, match="series_ticker|event_ticker"):
        collect_markets(
            _client(demo_key_files, transport),
            store_path=store_path,
            write_time=WRITE_TIME,
        )
    assert transport.requests == []
    assert not store_path.exists()


def test_collect_rejects_invalid_status_and_limit(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport([(FIXTURES / "markets_empty.json").read_bytes()])
    client = _client(demo_key_files, transport)
    with pytest.raises(ValueError, match="status"):
        collect_markets(
            client,
            store_path=tmp_path / "a.jsonl",
            write_time=WRITE_TIME,
            series_ticker="KXTEST",
            status="active",
        )
    with pytest.raises(ValueError, match="limit"):
        collect_markets(
            client,
            store_path=tmp_path / "b.jsonl",
            write_time=WRITE_TIME,
            series_ticker="KXTEST",
            limit=1001,
        )
    assert transport.requests == []


def test_collect_markets_defaults_to_limit_1000(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    transport = ScriptedTransport([(FIXTURES / "markets_empty.json").read_bytes()])
    collect_markets(
        _client(demo_key_files, transport),
        store_path=tmp_path / "kalshi.jsonl",
        write_time=WRITE_TIME,
        series_ticker="KXTEST",
    )
    assert "limit=1000" in transport.requests[0].url


def test_page_cap_has_absolute_maximum() -> None:
    assert _page_cap(series_ticker="KXTEST", event_ticker=None, limit=1) <= 200
    assert _page_cap(series_ticker=None, event_ticker="KXTEST-1", limit=1) <= 200


def test_page_cap_writes_no_partial_snapshot(
    tmp_path: Path, demo_key_files: tuple[Path, Path]
) -> None:
    looping = json.loads(
        (FIXTURES / "markets_unbounded_cursor.json").read_text(encoding="utf-8")
    )

    class LoopingTransport(ScriptedTransport):
        def __call__(self, request: HttpRequest) -> HttpResponse:
            self.requests.append(request)
            payload = dict(looping)
            payload["cursor"] = f"cursor-{len(self.requests)}"
            return HttpResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=json.dumps(payload).encode("utf-8"),
                retrieved_at=WRITE_TIME,
            )

    transport = LoopingTransport([])
    store_path = tmp_path / "kalshi.jsonl"
    with pytest.raises(ValueError, match="page"):
        collect_markets(
            _client(demo_key_files, transport),
            store_path=store_path,
            write_time=WRITE_TIME,
            series_ticker="KXPAGE",
            limit=100,
        )
    assert not store_path.exists() or read_snapshots(store_path) == ()


def test_read_snapshots_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.jsonl"
    target.write_text("{}\n", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    with pytest.raises(OSError):
        read_snapshots(link)


def test_metrics_reason_cardinality_is_bounded() -> None:
    exporter = MetricsExporter()
    for reason in sorted(COLLECTOR_REASONS):
        exporter.add_collector_error("kalshi", reason)
    with pytest.raises(ValueError, match="reason"):
        exporter.add_collector_error("kalshi", "order_rejected")
    text = exporter.render()
    for reason in COLLECTOR_REASONS:
        assert f'reason="{reason}"' in text
        assert 'venue="kalshi"' in text
