import json
import os
import subprocess
from pathlib import Path

import pytest
from centaur_tool_mermaid import client
from centaur_tool_mermaid.client import (
    CHROME_ARGS,
    PNG_SIGNATURE,
    RENDER_FAILED_NOTE,
    MermaidError,
    MermaidRenderError,
    MermaidSourceAttachedError,
    attach_source_enabled,
    find_chrome,
    post,
    render,
)

VALID = "flowchart LR\n  Slack --> API --> Sandbox\n"
PARSE_ERROR = (
    "Error: Error: Parse error on line 2:\n"
    "flowchart LR  A -->> -- B[\n"
    "-------------------^\n"
    "Expecting 'AMP', 'COLON', got 'TAGEND'\n"
    "Parser.parseError (https://mermaid-cli-intercept.invalid/x/chunk.mjs:1636:21)\n"
    "    at async render (file:///usr/lib/node_modules/x/src/index.js:10:2)\n"
)


class FakeRun:
    """Stand-in for subprocess.run that emulates mmdc and `slack upload`."""

    def __init__(
        self,
        *,
        mmdc_code=0,
        mmdc_stderr="",
        png=PNG_SIGNATURE + b"data",
        slack_code=0,
        slack_fail_suffix=None,
    ):
        self.calls: list[list[str]] = []
        self.mmdc_code = mmdc_code
        self.mmdc_stderr = mmdc_stderr
        self.png = png
        self.slack_code = slack_code
        self.slack_fail_suffix = slack_fail_suffix
        self.puppeteer_config: dict | None = None
        self.rendered_source: bytes | None = None
        self.uploads: dict[str, bytes] = {}

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if command[0].endswith("mmdc"):
            config = Path(command[command.index("--puppeteerConfigFile") + 1])
            self.puppeteer_config = json.loads(config.read_text())
            assert kwargs["env"]["PUPPETEER_SKIP_DOWNLOAD"] == "1"
            self.rendered_source = Path(command[command.index("--input") + 1]).read_bytes()
            if self.mmdc_code == 0:
                Path(command[command.index("--output") + 1]).write_bytes(self.png)
            return subprocess.CompletedProcess(command, self.mmdc_code, "", self.mmdc_stderr)
        path = Path(command[3])
        code = self.slack_code
        if self.slack_fail_suffix and path.suffix == self.slack_fail_suffix:
            code = 1
        if code == 0:
            self.uploads[path.name] = path.read_bytes()
        out = f"✓ Uploaded {path.name}\nF123" if code == 0 else "Error: not_in_channel"
        return subprocess.CompletedProcess(command, code, out, "")

    @property
    def uploaded(self):
        """Bytes of the uploaded PNG."""
        return next(data for name, data in self.uploads.items() if name.endswith(".png"))

    def commands(self, name):
        return [call for call in self.calls if call[0].endswith(name)]


@pytest.fixture
def tools_env(tmp_path, monkeypatch):
    chrome = tmp_path / "chrome"
    chrome.write_text("")
    monkeypatch.setattr(client.shutil, "which", lambda name: f"/usr/bin/{name}")
    return {"MERMAID_MMDC": "/usr/lib/node_modules/.bin/mmdc", "MERMAID_CHROME_PATH": str(chrome)}


def test_find_chrome_prefers_explicit_path(tmp_path):
    chrome = tmp_path / "custom-chrome"
    chrome.write_text("")
    assert find_chrome({"MERMAID_CHROME_PATH": str(chrome)}, home=tmp_path) == str(chrome)


def test_find_chrome_uses_newest_baked_chrome_for_testing(tmp_path):
    for version in ("99.0.1.2", "158.0.8127.2", "157.0.8103.38"):
        binary = tmp_path / ".agent-browser" / "browsers" / f"chrome-{version}" / "chrome"
        binary.parent.mkdir(parents=True)
        binary.write_text("")
    found = find_chrome({}, home=tmp_path)
    assert found.endswith("chrome-158.0.8127.2/chrome")


def test_find_chrome_reports_missing_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(client.shutil, "which", lambda name: None)
    with pytest.raises(MermaidError, match="no Chrome binary"):
        find_chrome({"MERMAID_CHROME_PATH": str(tmp_path / "missing")}, home=tmp_path)


def test_render_writes_png_using_baked_chrome_without_sandbox(tmp_path, tools_env):
    run = FakeRun()
    output = tmp_path / "out" / "diagram.png"

    result = render(VALID, output, run=run, env=tools_env)

    assert output.read_bytes().startswith(PNG_SIGNATURE)
    assert result == {
        "ok": True,
        "format": "png",
        "output": str(output),
        "bytes": output.stat().st_size,
    }
    assert run.puppeteer_config == {
        "executablePath": tools_env["MERMAID_CHROME_PATH"],
        "headless": True,
        "args": CHROME_ARGS,
    }
    assert "--no-sandbox" in CHROME_ARGS
    assert not list(output.parent.glob(".*.part"))


def test_render_parse_error_raises_cleaned_message_and_writes_nothing(tmp_path, tools_env):
    output = tmp_path / "diagram.png"

    with pytest.raises(MermaidRenderError) as excinfo:
        render(
            "flowchart LR\n  A -->> -- B[\n",
            output,
            run=FakeRun(mmdc_code=1, mmdc_stderr=PARSE_ERROR),
            env=tools_env,
        )

    message = str(excinfo.value)
    assert message.startswith("Error: Parse error on line 2:")
    assert "Expecting 'AMP'" in message
    assert "mermaid-cli-intercept" not in message
    assert "index.js" not in message
    assert not output.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["chrome"]


def test_render_rejects_non_png_output(tmp_path, tools_env):
    output = tmp_path / "diagram.png"
    with pytest.raises(MermaidRenderError, match="not a PNG"):
        render(VALID, output, run=FakeRun(png=b"<svg/>"), env=tools_env)
    assert not output.exists()


@pytest.mark.parametrize(
    ("source", "output", "message"),
    [
        ("   \n", "d.png", "empty"),
        (VALID, "d.svg", ".png"),
    ],
)
def test_render_validates_inputs_before_running(tmp_path, tools_env, source, output, message):
    run = FakeRun()
    with pytest.raises(MermaidRenderError, match=message):
        render(source, tmp_path / output, run=run, env=tools_env)
    assert run.calls == []


def test_post_uploads_png_to_thread_through_slack_upload(tmp_path, tools_env):
    run = FakeRun()
    keep = tmp_path / "kept.png"

    result = post(
        VALID,
        comment="Proposed architecture",
        alt_text="Architecture diagram",
        keep=keep,
        destination={"channel_id": "C0123456789", "thread_ts": "1700000000.000100"},
        run=run,
        env=tools_env,
    )

    upload, source_upload = run.commands("slack")
    assert upload[:3] == ["/usr/bin/slack", "upload", "C0123456789"]
    assert Path(upload[3]).name == "diagram.png"
    assert upload[4:] == [
        "--thread",
        "1700000000.000100",
        "--content-type",
        "image/png",
        "--comment",
        "Proposed architecture",
        "--alt-text",
        "Architecture diagram",
    ]
    assert run.uploaded.startswith(PNG_SIGNATURE)
    assert keep.read_bytes() == run.uploaded
    assert result["ok"] is True
    assert result["thread_ts"] == "1700000000.000100"
    assert "F123" in result["upload"]
    assert not Path(upload[3]).exists()
    # The editable source goes to the same thread, without repeating the caption.
    assert source_upload[:3] == ["/usr/bin/slack", "upload", "C0123456789"]
    assert Path(source_upload[3]).name == "diagram.mmd"
    assert source_upload[4:] == [
        "--thread",
        "1700000000.000100",
        "--content-type",
        "text/plain",
    ]
    assert result["source_filename"] == "diagram.mmd"
    assert "diagram.mmd" in result["source_upload"]
    assert not Path(source_upload[3]).exists()


@pytest.mark.parametrize(
    "source",
    [
        VALID,
        "flowchart LR\r\n  A[Café ☕] --> B\r\n",
        "%% no trailing newline\nsequenceDiagram\n  A->>B: hi\t\u00a0",
    ],
    ids=["lf", "crlf-unicode", "no-trailing-newline"],
)
def test_post_uploads_source_byte_identical_to_rendered_input(tools_env, source):
    run = FakeRun()

    result = post(
        source,
        filename="architecture",
        destination={"channel_id": "C1", "thread_ts": "1.2"},
        run=run,
        env=tools_env,
    )

    assert sorted(run.uploads) == ["architecture.mmd", "architecture.png"]
    assert run.uploads["architecture.mmd"] == source.encode("utf-8")
    assert run.uploads["architecture.mmd"] == run.rendered_source
    assert result["filename"] == "architecture.png"
    assert result["source_filename"] == "architecture.mmd"


def test_post_attaches_source_with_failure_note_when_render_fails(tools_env):
    source = "flowchart LR\n  A -->> -- B[\n"
    run = FakeRun(mmdc_code=1, mmdc_stderr=PARSE_ERROR)

    with pytest.raises(MermaidSourceAttachedError) as excinfo:
        post(
            source,
            filename="plan.png",
            comment="Proposed architecture",
            destination={"channel_id": "C1", "thread_ts": "1.2"},
            run=run,
            env=tools_env,
        )

    assert isinstance(excinfo.value, MermaidRenderError)
    assert "Parse error on line 2" in str(excinfo.value)
    assert excinfo.value.source_filename == "plan.mmd"
    assert "plan.mmd" in excinfo.value.upload
    [upload] = run.commands("slack")
    assert upload[2] == "C1"
    assert Path(upload[3]).name == "plan.mmd"
    assert upload[upload.index("--thread") + 1] == "1.2"
    assert upload[upload.index("--content-type") + 1] == "text/plain"
    note = upload[upload.index("--comment") + 1]
    assert note == f"Proposed architecture\n{RENDER_FAILED_NOTE}"
    assert "rendering failed" in note
    assert run.uploads == {"plan.mmd": source.encode("utf-8")}


def test_post_attaches_source_when_renderer_is_missing(tools_env, monkeypatch):
    run = FakeRun()
    env = {k: v for k, v in tools_env.items() if k != "MERMAID_MMDC"}
    monkeypatch.setattr(
        client.shutil, "which", lambda name: "/usr/bin/slack" if name == "slack" else None
    )

    with pytest.raises(MermaidSourceAttachedError, match="mmdc"):
        post(VALID, destination={"channel_id": "C1", "thread_ts": "1.2"}, run=run, env=env)

    assert list(run.uploads) == ["diagram.mmd"]
    assert run.commands("mmdc") == []


@pytest.mark.parametrize(
    "spawn_error",
    [FileNotFoundError(2, "No such file or directory"), PermissionError(13, "Permission denied")],
)
def test_post_attaches_source_when_renderer_cannot_start(tools_env, spawn_error):
    source = "flowchart LR\n  Slack --> API\r\n  API --> Sandbox  # café\n"
    run = FakeRun()

    def spawn_failing_run(command, **kwargs):
        if command[0].endswith("mmdc"):
            raise spawn_error
        return run(command, **kwargs)

    with pytest.raises(MermaidSourceAttachedError, match="could not start mermaid-cli"):
        post(
            source,
            filename="arch.png",
            comment="Proposed architecture",
            destination={"channel_id": "C1", "thread_ts": "1.2"},
            run=spawn_failing_run,
            env=tools_env,
        )

    assert run.uploads == {"arch.mmd": source.encode("utf-8")}
    [upload] = run.commands("slack")
    assert upload[upload.index("--thread") + 1] == "1.2"
    assert upload[upload.index("--comment") + 1] == f"Proposed architecture\n{RENDER_FAILED_NOTE}"


def test_post_attaches_source_when_configured_mmdc_path_does_not_exist(tmp_path, tools_env):
    """Spawning a nonexistent MERMAID_MMDC through the real subprocess.run still attaches."""
    run = FakeRun()
    env = {**tools_env, "MERMAID_MMDC": str(tmp_path / "missing" / "mmdc")}

    def real_mmdc_run(command, **kwargs):
        if command[0].endswith("mmdc"):
            return subprocess.run(command, **kwargs)
        return run(command, **kwargs)

    with pytest.raises(MermaidSourceAttachedError, match="could not start mermaid-cli"):
        post(
            VALID, destination={"channel_id": "C1", "thread_ts": "1.2"}, run=real_mmdc_run, env=env
        )

    assert run.uploads == {"diagram.mmd": VALID.encode("utf-8")}


def test_render_normalizes_spawn_errors(tmp_path, tools_env):
    def failing_run(command, **kwargs):
        raise PermissionError(13, "Permission denied")

    with pytest.raises(MermaidRenderError, match="could not start mermaid-cli"):
        render(VALID, tmp_path / "out.png", run=failing_run, env=tools_env)
    assert not (tmp_path / "out.png").exists()


def test_post_reports_slack_spawn_failure_as_mermaid_error(tools_env):
    def failing_run(command, **kwargs):
        if command[0].endswith("slack"):
            raise PermissionError(13, "Permission denied")
        return FakeRun()(command, **kwargs)

    with pytest.raises(MermaidError, match="could not start slack upload"):
        post(
            VALID,
            destination={"channel_id": "C1", "thread_ts": "1.2"},
            run=failing_run,
            env=tools_env,
        )


def test_post_render_failure_reports_when_source_upload_also_fails(tools_env):
    run = FakeRun(mmdc_code=1, mmdc_stderr=PARSE_ERROR, slack_code=1)
    with pytest.raises(MermaidRenderError) as excinfo:
        post(
            "flowchart LR\n  A -->> -- B[\n",
            destination={"channel_id": "C1", "thread_ts": "1.2"},
            run=run,
            env=tools_env,
        )
    assert not isinstance(excinfo.value, MermaidSourceAttachedError)
    assert "Parse error on line 2" in str(excinfo.value)
    assert "attaching the Mermaid source also failed" in str(excinfo.value)


def test_post_reports_source_upload_failure_after_png_posted(tools_env):
    run = FakeRun(slack_fail_suffix=".mmd")
    with pytest.raises(MermaidError, match=r"PNG was posted, but attaching diagram\.mmd failed"):
        post(VALID, destination={"channel_id": "C1", "thread_ts": "1.2"}, run=run, env=tools_env)
    assert list(run.uploads) == ["diagram.png"]


@pytest.mark.parametrize("value", ["0", "false", "No", " off "])
def test_attach_source_switch_disables_mmd_upload(tools_env, value):
    env = {**tools_env, "MERMAID_ATTACH_SOURCE": value}
    assert attach_source_enabled(env) is False
    run = FakeRun()

    result = post(VALID, destination={"channel_id": "C1", "thread_ts": "1.2"}, run=run, env=env)

    assert list(run.uploads) == ["diagram.png"]
    assert result["source_filename"] is None
    assert result["source_upload"] is None


def test_attach_source_switch_disabled_keeps_no_upload_on_render_failure(tools_env):
    env = {**tools_env, "MERMAID_ATTACH_SOURCE": "0"}
    run = FakeRun(mmdc_code=1, mmdc_stderr=PARSE_ERROR)
    with pytest.raises(MermaidRenderError) as excinfo:
        post(
            "flowchart LR\n  A -->> -- B[\n",
            destination={"channel_id": "C1", "thread_ts": "1.2"},
            run=run,
            env=env,
        )
    assert not isinstance(excinfo.value, MermaidSourceAttachedError)
    assert run.commands("slack") == []


@pytest.mark.parametrize("value", [None, "", "1", "true", "yes", "on"])
def test_attach_source_switch_defaults_on(value):
    env = {} if value is None else {"MERMAID_ATTACH_SOURCE": value}
    assert attach_source_enabled(env) is True


def test_post_reports_upload_failure(tools_env):
    run = FakeRun(slack_code=1)
    with pytest.raises(MermaidError, match="slack upload failed: Error: not_in_channel"):
        post(VALID, destination={"channel_id": "C1", "thread_ts": "1.2"}, run=run, env=tools_env)


def test_post_resolves_destination_from_session_context(monkeypatch, tools_env):
    import centaur_sdk.tool_sdk as tool_sdk

    monkeypatch.setattr(
        tool_sdk,
        "current_chat_destination",
        lambda: {"platform": "slack", "channel_id": "C0AJ07U8Z1N", "thread_ts": "1712.000001"},
    )
    run = FakeRun()

    post(VALID, run=run, env=tools_env)

    uploads = run.commands("slack")
    assert len(uploads) == 2
    for upload in uploads:
        assert upload[2] == "C0AJ07U8Z1N"
        assert upload[upload.index("--thread") + 1] == "1712.000001"


def test_post_refuses_non_slack_surfaces(monkeypatch, tools_env):
    import centaur_sdk.tool_sdk as tool_sdk

    monkeypatch.setattr(
        tool_sdk, "current_chat_destination", lambda: {"platform": "linear", "issue_id": "X"}
    )
    run = FakeRun()
    with pytest.raises(MermaidError, match="not Slack"):
        post(VALID, run=run, env=tools_env)
    assert run.calls == []


def _real_renderer_env() -> dict[str, str] | None:
    try:
        client.find_mmdc()
        client.find_chrome()
    except MermaidError:
        return None
    return dict(os.environ)


@pytest.mark.skipif(_real_renderer_env() is None, reason="mmdc and Chrome are not installed")
def test_real_mermaid_cli_renders_valid_and_rejects_invalid(tmp_path):
    good = tmp_path / "good.png"
    result = render(VALID, good, scale=1)
    assert good.read_bytes().startswith(PNG_SIGNATURE)
    assert result["bytes"] > 0

    bad = tmp_path / "bad.png"
    with pytest.raises(MermaidRenderError, match="Parse error"):
        render("flowchart LR\n  A -->> -- B[\n", bad, scale=1)
    assert not bad.exists()
