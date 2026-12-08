# Copyright (C) 2026 realvirtual GmbH
# This file is part of DeskAgent.
# AGPL-3.0-or-later - see LICENSE for details.


"""
Tests for graph_download_attachment file-name hardening (plan-2697 P4).

The Graph HTTP layer is replaced by a fake (``graph_request`` is monkeypatched in
the email module); the real write path runs against pytest's tmp_path. Only
synthetic names and content.

Covers:
- a harmless name (also with an umlaut) lands exactly in save_dir
- malicious names are rejected with a clear error and write nothing at all
  (save_dir is not even created): '../x.txt', '..\\x.txt', 'C:\\x.txt', '/etc/x',
  'CON.txt', 'nul', 'a:stream', U+202E names, empty / dots-only names
- an existing file is never overwritten: a numbered suffix is added
- the final resolve()/is_relative_to containment check
"""

import base64
import sys
from pathlib import Path

import pytest

MCP_DIR = Path(__file__).parent.parent.parent.parent / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from msgraph import base as graph_base  # noqa: E402
from msgraph import msgraph_email as em  # noqa: E402
from _untrusted import frame_body  # noqa: E402


CONTENT = b"synthetic attachment content"


class FakeGraph:
    """Returns one attachment with a configurable name."""

    def __init__(self):
        self.name = "report.pdf"
        self.content = CONTENT
        self.calls = []

    def __call__(self, endpoint, method="GET", params=None, json_body=None):
        self.calls.append((method, endpoint))
        return {
            "name": self.name,
            "contentBytes": base64.b64encode(self.content).decode("ascii"),
        }


@pytest.fixture
def graph(monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(em, "graph_request", fake)
    monkeypatch.setattr(graph_base, "get_access_token", lambda: "synthetic-token")
    monkeypatch.setattr(em, "mcp_log", lambda *a, **k: None)
    return fake


def _download(save_dir):
    """Run the tool and return the text inside its untrusted-content frame."""
    return frame_body(em.graph_download_attachment(
        message_id="synthetic-msg", attachment_id="synthetic-att", save_path=str(save_dir)))


def _all_files(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --- harmless names ------------------------------------------------------------

@pytest.mark.parametrize("name", ["report.pdf", "Prüfbericht Übersicht.pdf", "no_extension"])
def test_harmless_name_lands_exactly_in_save_dir(graph, tmp_path, name):
    save_dir = tmp_path / "in"
    graph.name = name
    out = _download(save_dir)
    assert out.startswith("SUCCESS"), out
    assert _all_files(tmp_path) == [f"in/{name}"]
    assert (save_dir / name).read_bytes() == CONTENT


def test_harmless_subfolder_name_is_reduced_to_basename(graph, tmp_path):
    save_dir = tmp_path / "in"
    graph.name = "sub/folder\\report.pdf"
    out = _download(save_dir)
    assert out.startswith("SUCCESS"), out
    assert _all_files(tmp_path) == ["in/report.pdf"]


# --- malicious names -----------------------------------------------------------

MALICIOUS_NAMES = [
    "../x.txt",
    "..\\x.txt",
    "sub/../../x.txt",
    "C:\\x.txt",
    "C:x.txt",
    "/etc/x",
    "\\\\server\\share\\x.txt",
    "CON.txt",
    "con",
    "nul",
    "NUL.tar.gz",
    "com1.log",
    "LPT9",
    "a:stream",
    "report.pdf:hidden",
    "invoice\u202efdp.exe",
    "line\nbreak.txt",
    "tab\there.txt",
    "",
    "   ",
    ".",
    "..",
    "...",
    " . . ",
    "trailing.dot.",
    "trailing space ",
    "pipe|name.txt",
]


@pytest.mark.parametrize("name", MALICIOUS_NAMES)
def test_malicious_name_is_rejected_and_nothing_is_written(graph, tmp_path, name):
    save_dir = tmp_path / "in"
    graph.name = name
    out = _download(save_dir)
    assert out.startswith("ERROR"), out
    assert "rejected, nothing written" in out
    assert not save_dir.exists()
    assert _all_files(tmp_path) == []
    assert not (tmp_path / "x.txt").exists()


def test_bidi_override_is_rejected_with_reason(graph, tmp_path):
    graph.name = "invoice\u202efdp.exe"
    out = _download(tmp_path / "in")
    assert "U+202E" in out


# --- no silent overwrite -------------------------------------------------------

def test_existing_file_is_not_overwritten(graph, tmp_path):
    save_dir = tmp_path / "in"
    save_dir.mkdir()
    (save_dir / "report.pdf").write_bytes(b"original")
    (save_dir / "report (1).pdf").write_bytes(b"original-1")

    out = _download(save_dir)

    assert out.startswith("SUCCESS"), out
    assert (save_dir / "report.pdf").read_bytes() == b"original"
    assert (save_dir / "report (1).pdf").read_bytes() == b"original-1"
    assert (save_dir / "report (2).pdf").read_bytes() == CONTENT
    assert "report (2).pdf" in out


def test_existing_file_without_extension_gets_suffix(graph, tmp_path):
    save_dir = tmp_path / "in"
    save_dir.mkdir()
    (save_dir / "notes").write_bytes(b"original")
    graph.name = "notes"
    out = _download(save_dir)
    assert out.startswith("SUCCESS"), out
    assert (save_dir / "notes").read_bytes() == b"original"
    assert (save_dir / "notes (1)").read_bytes() == CONTENT


# --- helper level --------------------------------------------------------------

def test_confined_target_rejects_escape(tmp_path):
    save_dir = tmp_path / "in"
    save_dir.mkdir()
    with pytest.raises(ValueError):
        em._confined_target(save_dir, "../x.txt")
    assert em._confined_target(save_dir, "ok.txt") == (save_dir / "ok.txt").resolve()


def test_safe_attachment_name_returns_basename():
    assert em._safe_attachment_name("a/b\\c.pdf") == "c.pdf"
    assert em._safe_attachment_name("Übersicht.pdf") == "Übersicht.pdf"
    with pytest.raises(ValueError):
        em._safe_attachment_name(None)
