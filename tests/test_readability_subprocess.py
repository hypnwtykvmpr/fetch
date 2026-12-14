"""Portable subprocess regressions for the retained runner and active worker."""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
import pytest

import mcp_server_fetch._worker as worker_module
import mcp_server_fetch.server as server_module
from mcp_server_fetch import readability_js

from .harness import FakeWeb, connect

PAGE = "https://example.com/article"
ARTICLE = """<html><head><title>Article</title></head><body><article>
<h1>Heading</h1><p>This is a <a href="https://example.com/x">link</a> in a paragraph with
 enough words to count as the main content of the page.</p></article></body></html>"""
NODE_VERSION = (
    "if sys.argv[1:] == ['-v']:\n    print('v24.0.0')\n    raise SystemExit\n"
)


@pytest.fixture
def bindir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Launch scratch Node/npm stand-ins with native Python, never a shell."""
    path = tmp_path / "bin"
    path.mkdir()
    real_popen = subprocess.Popen

    def which(name: str) -> str | None:
        script = path / name
        return str(script) if script.is_file() else None

    def popen(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, list) and Path(argv[0]).parent == path:
            # These stdlib-only stand-ins emulate non-Python executables.
            # Skip site startup so subprocess coverage cannot instrument the
            # shim and consume the external tool's timeout. Product Python
            # workers take the unchanged branch below and retain coverage.
            argv = [sys.executable, "-S", *argv]
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(readability_js, "find_on_path", which)
    monkeypatch.setattr(readability_js.subprocess, "Popen", popen)
    return path


def tool(bindir: Path, name: str, body: str) -> Path:
    script = bindir / name
    script.write_text(
        "import json, os, subprocess, sys, time\nfrom pathlib import Path\n" + body,
        encoding="utf-8",
    )
    return script


@pytest.fixture
def jsdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "javascript"
    path.mkdir()
    monkeypatch.setattr(readability_js, "javascript_dir", lambda: path)
    monkeypatch.setattr(readability_js, "_probed", False)
    monkeypatch.setattr(readability_js, "_node", None)
    return path


def install(jsdir: Path) -> None:
    modules = jsdir / "node_modules"
    modules.mkdir(exist_ok=True)
    lock = b"{}"
    (modules / ".package-lock.json").write_bytes(lock)
    digest = hashlib.sha256(lock).hexdigest()
    (jsdir / ".fetch-node-deps.sha256").write_bytes(f"{digest}\n".encode("ascii"))
    for name in readability_js.JS_DEPENDENCIES:
        package = jsdir / "node_modules" / name
        package.mkdir(parents=True)
        (package / "package.json").write_text("{}")


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_dead(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


async def test_hanging_node_is_killed_and_the_call_falls_back(
    web: FakeWeb, bindir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = bindir / "pids"
    helper = tool(
        bindir,
        "hung-node",
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        + f"Path({str(pids)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\n"
        + "time.sleep(60)\n",
    )
    monkeypatch.setattr(
        worker_module, "find_node", lambda: (sys.executable, str(helper))
    )
    monkeypatch.setattr(server_module, "_NODE_TIMEOUT", 1.0)
    web.add(
        PAGE, httpx.Response(200, text=ARTICLE, headers={"content-type": "text/html"})
    )
    started = time.monotonic()
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await session.call_tool("fetch", {"url": PAGE})
    assert time.monotonic() - started < 10
    assert result.is_error is False
    [content] = result.content
    assert content.type == "text"
    assert "This is a link in a paragraph" in content.text
    assert "https://example.com/x" not in content.text
    for pid in map(int, pids.read_text().split()):
        assert wait_dead(pid), f"process {pid} outlived the timeout"


async def test_extraction_does_not_block_other_requests(
    web: FakeWeb, bindir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = bindir / "started"
    helper = tool(
        bindir, "hung-node", f"Path({str(started)!r}).touch()\ntime.sleep(60)\n"
    )
    monkeypatch.setattr(
        worker_module, "find_node", lambda: (sys.executable, str(helper))
    )
    monkeypatch.setattr(server_module, "_NODE_TIMEOUT", 2.0)
    web.add(
        PAGE, httpx.Response(200, text=ARTICLE, headers={"content-type": "text/html"})
    )
    async with connect(ignore_robots_txt=True) as (session, _):
        fetched: list[float] = []
        listed = float("inf")

        async def call() -> None:
            await session.call_tool("fetch", {"url": PAGE})
            fetched.append(time.monotonic())

        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            with anyio.fail_after(10):
                while not started.exists():
                    await anyio.sleep(0.02)
            tools = await session.list_tools()
            listed = time.monotonic()
            assert [t.name for t in tools.tools] == ["fetch"]
        assert listed < fetched[0] - 1


def test_unprovisioned_dependencies_never_start_npm(
    bindir: Path, jsdir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    tool(bindir, "node", NODE_VERSION)
    attempted = bindir / "npm-started"
    tool(bindir, "npm", f"Path({str(attempted)!r}).touch()")
    assert readability_js.node_path() is None
    assert not attempted.exists()
    out, err = capfd.readouterr()
    assert out == ""
    assert "dependencies are not provisioned" in err


def test_failed_extraction_stderr_goes_to_stderr_not_stdout(
    bindir: Path, jsdir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    install(jsdir)
    tool(
        bindir,
        "node",
        NODE_VERSION
        + "print('on stdout')\nprint('TypeError: x', file=sys.stderr)\nraise SystemExit(1)\n",
    )
    assert readability_js.extract_article(ARTICLE) is None
    out, err = capfd.readouterr()
    assert out == ""
    assert "TypeError: x" in err and "Readability.js failed (exit 1)" in err


def test_children_do_not_read_the_servers_stdin(
    bindir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "stdin"
    script = tool(
        bindir, "reader", f"Path({str(seen)!r}).write_text(sys.stdin.read())\n"
    )
    real_popen = subprocess.Popen
    inputs: list[Any] = []

    def popen(*args: Any, **kwargs: Any) -> Any:
        inputs.append(kwargs["stdin"])
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(readability_js.subprocess, "Popen", popen)
    done = readability_js._run([str(script)], timeout=5)
    assert done is not None and done.returncode == 0
    assert inputs == [subprocess.DEVNULL]
    assert seen.read_text() == ""


# --- #5752: never from the working directory --------------------------------


def executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"test-only program marker")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_find_on_path_skips_the_working_directory_and_relative_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A `node` in the working directory, reachable through an empty or a
    # relative PATH entry, is never the one found.
    name = "node.exe" if sys.platform == "win32" else "node"
    planted = executable(tmp_path / "cwd" / name)
    on_path = executable(tmp_path / "bin" / name)
    monkeypatch.chdir(planted.parent)
    path = os.pathsep.join(["", ".", "cwd", str(on_path.parent)])
    monkeypatch.setenv("PATH", path)
    assert readability_js.find_on_path(on_path.name) == str(on_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["", "."]))
    assert readability_js.find_on_path(on_path.name) is None


def test_find_on_path_skips_files_that_are_not_executable_programs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the POSIX lookup policy on every runner. Simulate os.access
    # for the unexecutable file because Windows has no POSIX mode bits.
    monkeypatch.setattr(readability_js.sys, "platform", "linux")
    (tmp_path / "a" / "node").mkdir(parents=True)  # a directory
    (tmp_path / "b").mkdir()
    non_executable = tmp_path / "b" / "node"
    non_executable.write_text("")
    found = executable(tmp_path / "c" / "node")
    monkeypatch.setattr(
        readability_js.os, "access", lambda path, mode: Path(path) == found
    )
    path = os.pathsep.join(str(tmp_path / d) for d in "abc")
    assert readability_js.find_on_path("node", path=path) == str(found)


def test_find_on_path_tries_each_pathext_extension_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows would run `node.exe` from the working directory before the
    # `node.CMD` on PATH; find_on_path takes only the one on PATH.
    executable(tmp_path / "cwd" / "node.exe")
    on_path = executable(tmp_path / "bin" / "node.CMD")
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setattr(readability_js.sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;;.CMD")
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(on_path.parent)]))
    assert readability_js.find_on_path("node") == str(on_path)
    # A name that already carries one of the extensions is looked up as is.
    assert readability_js.find_on_path("node.CMD") == str(on_path)
    assert readability_js.find_on_path("node.exe") is None


def test_find_on_path_defaults_pathext_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = executable(tmp_path / "npm.BAT")
    monkeypatch.setattr(readability_js.sys, "platform", "win32")
    monkeypatch.delenv("PATHEXT", raising=False)
    assert readability_js.find_on_path("npm", path=str(tmp_path)) == str(found)


def test_find_on_path_without_path_uses_the_default_search_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setattr(readability_js.os, "defpath", "")
    assert readability_js.find_on_path("sh") is None


def test_taskkill_defaults_to_c_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SystemRoot", raising=False)
    assert readability_js._taskkill() == r"C:\Windows\System32\taskkill.exe"


def test_children_on_windows_skip_the_working_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FETCH_TEST_MARKER", "kept")
    monkeypatch.setattr(readability_js.sys, "platform", "linux")
    assert readability_js._child_env() is None
    monkeypatch.setattr(readability_js.sys, "platform", "win32")
    env = readability_js._child_env()
    assert env is not None
    assert env["NoDefaultCurrentDirectoryInExePath"] == "1"
    assert env["FETCH_TEST_MARKER"] == "kept"


# --- #5658: tests run the children under stretched budgets ------------------


def test_children_use_the_configured_time_budgets(
    jsdir: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(readability_js, "VERSION_TIMEOUT_SECONDS", 12.0)
    monkeypatch.setattr(readability_js, "EXTRACT_TIMEOUT_SECONDS", 31.0)
    install(jsdir)
    monkeypatch.setattr(readability_js, "find_on_path", lambda name: f"/x/{name}")
    timeouts: list[float] = []

    def run(argv: list[str], timeout: float, cwd: Path | None = None) -> Any:
        timeouts.append(timeout)
        # Extraction exits 1, so the call falls back without reading output.
        code = 1 if argv[1].endswith("ExtractArticle.js") else 0
        return subprocess.CompletedProcess(argv, code, "v24.0.0\n", "")

    monkeypatch.setattr(readability_js, "_run", run)
    assert readability_js.extract_article(ARTICLE) is None
    assert timeouts == [12.0, 31.0]
    assert "Readability.js failed (exit 1)" in capfd.readouterr().err


# --- Each way Readability.js can be unavailable falls back -------------------


def test_no_node_on_path(
    bindir: Path, jsdir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    assert readability_js.extract_article(ARTICLE) is None
    assert "Node.js was not found on PATH" in capfd.readouterr().err


@pytest.mark.parametrize(
    "body",
    ["print('v12.22.0')", "print('garbage')", "raise SystemExit(3)", "time.sleep(60)"],
)
def test_old_or_broken_node(
    bindir: Path,
    jsdir: Path,
    body: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(readability_js, "VERSION_TIMEOUT_SECONDS", 0.5)
    tool(bindir, "node", body)
    assert readability_js.node_path() is None
    assert "Node.js >= 14 is needed" in capfd.readouterr().err


def test_probe_runs_once_per_process(bindir: Path, jsdir: Path) -> None:
    calls = bindir / "calls"
    node = tool(
        bindir,
        "node",
        f"with Path({str(calls)!r}).open('a') as f: f.write('x\\n')\n" + NODE_VERSION,
    )
    install(jsdir)
    assert readability_js.node_path() == str(node)
    assert readability_js.node_path() == str(node)
    assert calls.read_text() == "x\n"


def test_unstartable_node(
    bindir: Path,
    jsdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    tool(bindir, "node", "")

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise OSError("unstartable helper")

    monkeypatch.setattr(readability_js.subprocess, "Popen", unavailable)
    assert readability_js.node_path() is None
    assert "could not start" in capfd.readouterr().err


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("null", ""),
        ('{"content": null}', ""),
        ('{"content": "<div><p>hi</p></div>"}', "<div><p>hi</p></div>"),
        (None, None),
        ("{", None),
    ],
)
def test_extraction_outcomes(
    bindir: Path, jsdir: Path, body: str | None, expected: str | None
) -> None:
    install(jsdir)
    code = f"Path(sys.argv[5]).write_text({body!r})\n" if body is not None else ""
    tool(bindir, "node", NODE_VERSION + code)
    assert readability_js.extract_article(ARTICLE) == expected


def test_extraction_gets_the_page_and_runs_extractarticle(
    bindir: Path, jsdir: Path, tmp_path: Path
) -> None:
    install(jsdir)
    copy, args = tmp_path / "seen.html", tmp_path / "args"
    tool(
        bindir,
        "node",
        NODE_VERSION
        + f"Path({str(args)!r}).write_text(sys.argv[1])\n"
        + f"Path({str(copy)!r}).write_text(Path(sys.argv[3]).read_text(encoding='utf-8'), encoding='utf-8')\n"
        + 'Path(sys.argv[5]).write_text(\'{"content": "<p>ok</p>"}\')\n',
    )
    assert readability_js.extract_article("<p>é</p>") == "<p>ok</p>"
    assert copy.read_text(encoding="utf-8") == "<p>é</p>"
    assert args.read_text().strip() == str(jsdir / "ExtractArticle.js")


def test_kill_tree_uses_taskkill_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[list[str]] = []
    killed: list[bool] = []

    class Proc:
        pid = 4242

        def kill(self) -> None:
            killed.append(True)

    monkeypatch.setattr(readability_js.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    monkeypatch.setattr(
        readability_js.subprocess, "run", lambda argv, **_: runs.append(argv)
    )
    readability_js._kill_tree(cast("subprocess.Popen[str]", Proc()))
    # By its full path in System32 (#5752), never a bare name Windows would
    # also look up in the working directory.
    assert runs == [[r"D:\Win\System32\taskkill.exe", "/F", "/T", "/PID", "4242"]]
    assert killed == [True]


def test_kill_tree_kills_the_child_when_taskkill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[bool] = []
    timeouts: list[Any] = []

    class Proc:
        pid = 4242

        def kill(self) -> None:
            killed.append(True)

    def run(argv: list[str], **kwargs: Any) -> None:
        timeouts.append(kwargs.get("timeout"))
        raise OSError("taskkill is blocked")

    monkeypatch.setattr(readability_js.sys, "platform", "win32")
    monkeypatch.setattr(readability_js.subprocess, "run", run)
    readability_js._kill_tree(cast("subprocess.Popen[str]", Proc()))
    assert timeouts == [readability_js.KILL_TIMEOUT_SECONDS]
    assert killed == [True]


@pytest.mark.parametrize("kill_tree", [False, True])
def test_timeout_reaps_without_draining_descendant_pipes(
    kill_tree: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    with ExitStack() as stack:
        stdout = stack.enter_context((tmp_path / "stdout").open("w+b"))

        class Proc:
            stdin = stderr = None
            returncode = 0

            def kill(self) -> None:
                events.append("kill")

            def wait(self, timeout: float) -> None:
                events.append("reap")

        proc = cast("subprocess.Popen[bytes]", Proc())
        proc.stdout = stdout
        monkeypatch.setattr(readability_js, "_wait", lambda *_: "timed out")
        monkeypatch.setattr(
            readability_js, "_kill_tree", lambda _: events.append("kill tree")
        )
        assert (
            readability_js.supervise_process(
                proc, ["node"], 1.0, None, None, None, kill_tree=kill_tree
            )
            is None
        )
        assert events == ["kill tree" if kill_tree else "kill", "reap"]


def test_kill_tree_tolerates_a_group_already_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[bool] = []

    class Proc:
        pid = 4242

        def kill(self) -> None:
            killed.append(True)

    def gone(pid: int, sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(readability_js.sys, "platform", "linux")
    monkeypatch.setattr(readability_js.os, "killpg", gone, raising=False)
    monkeypatch.setattr(readability_js.signal, "SIGKILL", 9, raising=False)
    readability_js._kill_tree(cast("subprocess.Popen[str]", Proc()))
    assert killed == [True]


def test_a_failed_second_run_keeps_the_first_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = (
        "<html><body><p>short shell</p><div hidden><p>"
        + "long hidden content " * 20
        + "</p></div></body></html>"
    )
    results = iter(["<p>short shell</p>", None])
    monkeypatch.setattr(worker_module, "_node_readability", lambda *a: next(results))
    monkeypatch.setattr(worker_module, "_python_readability", lambda html: "")
    result = worker_module.run(
        {
            "mode": "markdown",
            "html": page,
            "page_url": PAGE,
            "links": False,
            "sanitize": False,
            "node": ["node"],
            "node_timeout": 5,
            "budget": 30,
        }
    )
    assert result["content"].strip() == "short shell"


def test_unavailable_readability_js_falls_back_to_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_module, "find_node", lambda: None)
    text = server_module.extract_content_from_html(ARTICLE)
    assert "This is a link in a paragraph" in text
    assert "https://example.com/x" not in text


# --- Bounded reads of what a child produces ----------------------------------


def test_child_output_is_collected_up_to_a_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The child writes far more than the limit to both streams; it is not
    # blocked on a full pipe, and only the limit is kept of each.
    monkeypatch.setattr(readability_js, "OUTPUT_LIMIT_BYTES", 1000)
    script = (
        "import sys\n"
        "for _ in range(64):\n"
        "    sys.stdout.write('o' * 16384); sys.stderr.write('e' * 16384)\n"
    )
    done = readability_js._run([sys.executable, "-c", script], timeout=30)
    assert done is not None
    assert done.returncode == 0
    assert done.stdout == "o" * 1000
    assert done.stderr == "e" * 1000


def test_child_output_is_decoded_as_utf8_with_replacement() -> None:
    script = "import sys; sys.stdout.buffer.write('é'.encode() + b'\\xff')"
    done = readability_js._run([sys.executable, "-c", script], timeout=30)
    assert done is not None
    assert done.stdout == "é�"


def test_oversized_article_json_falls_back(
    bindir: Path,
    jsdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    # Output over the limit is not read whole: it counts as a failed run.
    install(jsdir)
    monkeypatch.setattr(readability_js, "ARTICLE_LIMIT_BYTES", 1000)
    content = "x" * 2000
    output = '{"content": "' + content + '"}'
    tool(bindir, "node", NODE_VERSION + f"Path(sys.argv[-1]).write_text({output!r})\n")
    assert readability_js.extract_article(ARTICLE) is None
    assert "Readability.js wrote more than 1000 bytes" in capfd.readouterr().err


def test_article_json_within_the_limit_is_read(
    bindir: Path, jsdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(jsdir)
    monkeypatch.setattr(readability_js, "ARTICLE_LIMIT_BYTES", 1000)
    output = '{"content": "<p>fits</p>"}'
    tool(bindir, "node", NODE_VERSION + f"Path(sys.argv[-1]).write_text({output!r})\n")
    assert readability_js.extract_article(ARTICLE) == "<p>fits</p>"


def test_read_file_capped(tmp_path: Path) -> None:
    path = tmp_path / "out"
    path.write_bytes("é".encode() * 3)
    assert readability_js.read_file_capped(path, 6) == "ééé"
    assert readability_js.read_file_capped(path, 5) is None
    assert readability_js.read_file_capped(tmp_path / "missing", 5) is None


def test_large_input_is_fed_while_output_is_drained() -> None:
    # The child echoes its stdin as it reads it, so it blocks on a full stdout
    # pipe unless that is drained while the input is still being written.
    script = (
        "import sys\n"
        "while chunk := sys.stdin.buffer.read1(65536):\n"
        "    sys.stdout.buffer.write(chunk); sys.stdout.buffer.flush()\n"
    )
    data = b"x" * (4 * 1024 * 1024)
    done = readability_js._run(
        [sys.executable, "-c", script], timeout=60, input=data, output_limit=1000
    )
    assert done is not None
    assert done.returncode == 0
    assert done.stdout == "x" * 1000


def test_input_stops_when_the_child_times_out() -> None:
    # The child never reads; the run still ends at its timeout.
    started = time.monotonic()
    done = readability_js._run(
        [sys.executable, "-c", "import time; time.sleep(3600)"],
        timeout=1,
        input=b"x" * (4 * 1024 * 1024),
    )
    assert done is None
    assert time.monotonic() - started < 1 + readability_js.KILL_TIMEOUT_SECONDS + 3
