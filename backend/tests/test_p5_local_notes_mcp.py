"""Deterministic tests for the Local Notes / Obsidian stdio MCP server."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

_NOTES_DIR = Path(__file__).resolve().parents[2] / "mcp-servers" / "local-notes"


def _load_local_notes_modules() -> tuple[ModuleType, ModuleType]:
    vault_spec = importlib.util.spec_from_file_location("_p5_local_notes_vault", _NOTES_DIR / "vault.py")
    assert vault_spec is not None and vault_spec.loader is not None
    vault_mod = importlib.util.module_from_spec(vault_spec)
    sys.modules["_p5_local_notes_vault"] = vault_mod
    vault_spec.loader.exec_module(vault_mod)

    server_spec = importlib.util.spec_from_file_location("_p5_local_notes_server", _NOTES_DIR / "server.py")
    assert server_spec is not None and server_spec.loader is not None
    server_mod = importlib.util.module_from_spec(server_spec)
    prior_vault = sys.modules.get("vault")
    sys.modules["vault"] = vault_mod
    sys.modules["_p5_local_notes_server"] = server_mod
    try:
        server_spec.loader.exec_module(server_mod)
    finally:
        if prior_vault is None:
            sys.modules.pop("vault", None)
        else:
            sys.modules["vault"] = prior_vault
    return vault_mod, server_mod


notes_vault, notes_server = _load_local_notes_modules()


def test_stdio_jsonrpc_list_read_search_and_append(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / ".obsidian").mkdir()
    (root / ".obsidian" / "secret.md").write_text("hidden", encoding="utf-8")
    (root / "ideas.md").write_text(
        "# Ideas\nWorking on [[Architecture]] with #seraph and #local-first.\n",
        encoding="utf-8",
    )
    (root / "notes.txt").write_text("Plain text entry\n", encoding="utf-8")
    (root / "binary.exe").write_bytes(b"\x00\x01")

    vault = notes_vault.LocalNotesVault(root)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "ping"},  # notification: no id
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "notes_list", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "notes_search", "arguments": {"query": "#seraph"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "notes_read", "arguments": {"path": "ideas.md"}}},
    ]
    stdin = io.StringIO("[]\n" + "\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    notes_server.serve_stdio(vault, stdin=stdin, stdout=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert lines[0]["error"]["code"] == -32600
    assert [line["id"] for line in lines[1:]] == [1, 2, 3, 4, 5]

    listed = json.loads(lines[3]["result"]["content"][0]["text"])
    assert [entry["path"] for entry in listed] == ["ideas.md", "notes.txt"]

    searched = json.loads(lines[4]["result"]["content"][0]["text"])
    assert len(searched) == 1
    assert searched[0]["path"] == "ideas.md"
    assert "seraph" in searched[0]["tags"]
    assert "Architecture" in searched[0]["wikilinks"]

    read = json.loads(lines[5]["result"]["content"][0]["text"])
    assert read["truncated"] is False
    assert "[[Architecture]]" in read["content"]

    # Direct read/append of hidden dot-prefixed paths refused
    for hidden_op in (
        notes_server.call_tool(vault, "notes_read", {"path": ".obsidian/secret.md"}),
        notes_server.call_tool(vault, "notes_append_note", {"path": ".obsidian/secret.md", "content": "x", "confirmed": True}),
    ):
        assert hidden_op["isError"] is True

    # Append fails closed without strict boolean confirmed=True
    for bad_confirm in (None, False, 1, "true"):
        args = {"path": "ideas.md", "content": "x"}
        if bad_confirm is not None:
            args["confirmed"] = bad_confirm
        denied = notes_server.call_tool(vault, "notes_append_note", args)
        assert denied["isError"] is True
        assert "confirmed=true" in denied["content"][0]["text"]

    # Append cap refused
    too_big = notes_server.call_tool(
        vault,
        "notes_append_note",
        {"path": "ideas.md", "content": "z" * (notes_vault.MAX_APPEND_BYTES + 1), "confirmed": True},
    )
    assert too_big["isError"] is True

    # Confirmed append succeeds
    ok = notes_server.call_tool(vault, "notes_append_note", {"path": "ideas.md", "content": "Added line\n", "confirmed": True})
    assert ok["isError"] is False
    assert "Added line" in (root / "ideas.md").read_text(encoding="utf-8")


def test_vault_blocks_symlinks_hardlinks_traversal_bad_ext_and_utf8_truncation(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.md").write_text("SECRET", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (root / "link.md").symlink_to(outside)
    (root / "symdir").symlink_to(outside_dir)
    os.link(outside, root / "hardlink.md")

    # Place a 4-byte UTF-8 emoji straddling MAX_READ_BYTES
    pad = b"a" * (notes_vault.MAX_READ_BYTES - 2)
    big = root / "big.md"
    big.write_bytes(pad + "🚀".encode("utf-8") + b"tail")

    vault = notes_vault.LocalNotesVault(root)

    for bad_path in (
        "../secret.md",
        "/etc/passwd.md",
        "link.md",
        "symdir/nested.md",
        "hardlink.md",
        ".hidden.md",
        "file.exe",
    ):
        res = notes_server.call_tool(vault, "notes_read", {"path": bad_path})
        assert res["isError"] is True, f"expected refusal for {bad_path}"

    # Symlink and hardlink do not appear in usable listing (hardlink skipped when reading fails)
    assert [e.path for e in vault.list_notes()] == ["big.md"]

    # Read cap truncates cleanly at 256 KiB without splitting multi-byte UTF-8 into U+FFFD
    content = vault.read_note("big.md")
    assert content.truncated is True
    assert not content.content.endswith("\ufffd")
    assert len(content.content.encode("utf-8")) == notes_vault.MAX_READ_BYTES - 2

    # Root itself must not be unset, control-char, or a symlink
    monkeypatch.delenv("SERAPH_NOTES_ROOT", raising=False)
    with pytest.raises(notes_vault.LocalNotesError):
        notes_vault.LocalNotesVault()

    with pytest.raises(notes_vault.LocalNotesError):
        notes_vault.LocalNotesVault(str(root) + "\x00bad")

    sym_root = tmp_path / "sym-root"
    sym_root.symlink_to(root)
    with pytest.raises(notes_vault.LocalNotesError):
        notes_vault.LocalNotesVault(sym_root)


def test_stdio_rejects_invalid_jsonrpc_envelopes_and_oversized_lines(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    vault = notes_vault.LocalNotesVault(root)

    invalid_lines = [
        json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}),
        json.dumps({"foo": "bar"}),
        json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": [1, 2]}),
        "x" * (notes_server.MAX_LINE_BYTES + 128),
        json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}),
    ]
    stdin = io.StringIO("\n".join(invalid_lines) + "\n")
    stdout = io.StringIO()
    notes_server.serve_stdio(vault, stdin=stdin, stdout=stdout)

    replies = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(replies) == 6
    for err in replies[:5]:
        assert err["error"]["code"] == -32600
    assert replies[5] == {"jsonrpc": "2.0", "id": 9, "result": {}}
