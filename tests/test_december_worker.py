"""Regression tests for the active extractor's resource and rendering limits."""

import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup

from mcp_server_fetch import _worker, memory, readability_js


def test_table_expansion_shares_one_allowance_per_document() -> None:
    soup = BeautifulSoup(
        '<table><tr><th colspan="0003">A</th><th colspan="1000">B</th>'
        '<td colspan="3">C</td><td colspan="auto">D</td></tr></table>',
        "html.parser",
    )

    _worker._limit_colspans(soup)

    assert [tag["colspan"] for tag in soup.find_all(["th", "td"])] == [
        "3",
        "999",
        "1",
        "1",
    ]


def test_truncation_preserves_utf8_boundaries() -> None:
    assert _worker._cap_markdown("café", 5) == "café"
    result = _worker._cap_markdown("café later", 4)
    assert result.startswith("caf\n\n")
    assert result.endswith("truncated at 4 bytes.</error>")


def test_worker_rejects_complete_node_output_above_the_capture_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article = "<p>Readable article</p>"
    payload = json.dumps(article)
    node = [sys.executable, "-S", "-c", f"import sys; sys.stdout.write({payload!r})"]
    monkeypatch.setattr(_worker, "_NODE_MAX_OUTPUT", len(payload) - 1)
    assert _worker._node_readability("<p>Input</p>", node, 10) is None
    monkeypatch.setattr(_worker, "_NODE_MAX_OUTPUT", len(payload))
    assert _worker._node_readability("<p>Input</p>", node, 10) == article


def test_kernel_limit_helper_needs_no_parent_handle_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory.sys, "platform", "linux")
    assert memory.limit_child(123, 1024)() is None


def test_watcher_stops_a_child_when_memory_limit_is_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock(pid=123)
    child.wait.side_effect = subprocess.TimeoutExpired("child", 0.05)
    read = Mock(side_effect=[None, 1024, 1025])
    monkeypatch.setattr(memory, "watcher", lambda: read)
    assert readability_js._wait(child, 1, 1024) == "used more than 1024 bytes of memory"
    assert [call.args for call in read.call_args_list] == [(123,), (123,), (123,)]


def test_watcher_accepts_a_clean_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    child = Mock(pid=123)
    child.wait.side_effect = [subprocess.TimeoutExpired("child", 0.05), 0]
    monkeypatch.setattr(memory, "watcher", lambda: lambda pid: 1024)
    assert readability_js._wait(child, 1, 1024) is None
    assert child.wait.call_count == 2


def test_watcher_keeps_the_existing_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    child = Mock(pid=123)
    child.wait.side_effect = subprocess.TimeoutExpired("child", 0.05)
    clock = iter([0.0, 0.0, 0.06])
    monkeypatch.setattr(
        readability_js, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    monkeypatch.setattr(memory, "watcher", lambda: lambda pid: None)
    assert readability_js._wait(child, 0.05, 1024) == "did not finish within 0.1 s"
    child.wait.assert_called_once_with(timeout=0.05)


@pytest.mark.parametrize("limit_applied", [True, False])
def test_optional_kernel_limit_handle_is_cleaned_up(
    monkeypatch: pytest.MonkeyPatch, limit_applied: bool
) -> None:
    child = Mock(pid=123)
    release = Mock()
    limit_child = Mock(return_value=release)
    if not limit_applied:
        limit_child.side_effect = OSError("limit unavailable")
    completed = subprocess.CompletedProcess(["node"], 0, "ok", "")
    supervisor = Mock(return_value=completed)
    monkeypatch.setattr(readability_js.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(memory, "limit_child", limit_child)
    monkeypatch.setattr(readability_js, "supervise_process", supervisor)
    assert readability_js._run(["node"], 1, memory_limit=1024) is completed
    limit_child.assert_called_once_with(123, 1024)
    assert release.call_count == int(limit_applied)


def test_expired_page_budget_never_starts_the_legacy_extractor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = Mock()
    monkeypatch.setattr(readability_js, "node_path", probe)
    assert readability_js.extract_article("<p>Page</p>", timeout=0) is None
    probe.assert_not_called()
