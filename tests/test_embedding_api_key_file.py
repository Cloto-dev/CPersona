"""Tests for file-backed ``CPERSONA_EMBEDDING_API_KEY_FILE`` via ``fileperms.read_private``."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from cpersona import config, embedding_service, vector
from cpersona._vendored_mcp_common import fileperms


def _write_private_key(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    if fileperms.mode_bits_are_enforced():
        os.chmod(path, mode)
    return path


def test_key_file_loads_and_strips_whitespace_in_http_and_api_modes(tmp_path: Path, monkeypatch):
    secret = "tok_file_secret_value_12345"
    key_file = _write_private_key(tmp_path / "embed.key", f"  {secret}\r\n")

    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "env_key_should_not_win")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:8401/embed")

    client = vector.build_embedding_client()
    assert client is not None
    assert client._api_key == secret

    seen_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization", ""))
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(
                200,
                json={"identity": {"model": "test-model", "dimension": 4}, "fingerprint": "fp-1", "incomplete": []},
            )
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3, 0.4]]})

    async def run_http():
        client._transport = httpx.MockTransport(handler)
        await client.initialize()
        try:
            vecs = await client.embed(["hello"])
            caps = await client.capabilities()
            assert vecs == [[0.1, 0.2, 0.3, 0.4]]
            assert caps is not None and caps.fingerprint == "fp-1"
        finally:
            await client.close()

    asyncio.run(run_http())
    assert seen_headers == [f"Bearer {secret}", f"Bearer {secret}"]

    # Same key file works in mode=api
    monkeypatch.setattr(config, "EMBEDDING_MODE", "api")
    monkeypatch.setattr(config, "EMBEDDING_API_URL", "https://api.example.test/v1/embeddings")
    api_client = vector.build_embedding_client()
    assert api_client is not None
    assert api_client._api_key == secret

    api_seen: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        api_seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async def run_api():
        api_client._transport = httpx.MockTransport(api_handler)
        await api_client.initialize()
        try:
            vecs = await api_client.embed(["hello"])
            assert vecs == [[1.0, 0.0]]
        finally:
            await api_client.close()

    asyncio.run(run_api())
    assert api_seen == [f"Bearer {secret}"]


def test_key_file_unset_falls_back_to_env_key(monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", "")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "env_key_only")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:8401/embed")

    client = vector.build_embedding_client()
    assert client is not None
    assert client._api_key == "env_key_only"


def test_key_file_rejects_bad_permissions_symlinks_and_invalid_contents_naming_setting(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "env_fallback_must_not_mask_error")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:8401/embed")

    # Missing file — error names CPERSONA_EMBEDDING_API_KEY_FILE
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(tmp_path / "missing.key"))
    with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE"):
        vector.build_embedding_client()

    # Directory (not a regular file) — error names CPERSONA_EMBEDDING_API_KEY_FILE
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(tmp_path))
    with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE.*regular file"):
        vector.build_embedding_client()

    # Symlink — error names CPERSONA_EMBEDDING_API_KEY_FILE
    real_file = _write_private_key(tmp_path / "real.key", "tok_valid_12345\n")
    link_file = tmp_path / "link.key"
    link_file.symlink_to(real_file)
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(link_file))
    with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE"):
        vector.build_embedding_client()

    # Group/world readable on POSIX — error names CPERSONA_EMBEDDING_API_KEY_FILE
    if fileperms.mode_bits_are_enforced():
        broad = _write_private_key(tmp_path / "broad.key", "tok_valid_12345\n", mode=0o644)
        monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(broad))
        with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE.*owner-only"):
            vector.build_embedding_client()

    # Empty / whitespace-only file
    empty = _write_private_key(tmp_path / "empty.key", "  \n\t ")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(empty))
    with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE is empty"):
        vector.build_embedding_client()

    # Invalid UTF-8 — secret bytes never echoed
    bad_utf8 = tmp_path / "bad_utf8.key"
    bad_utf8.write_bytes(b"\xff\xfeSECRET_DO_NOT_LEAK")
    if fileperms.mode_bits_are_enforced():
        os.chmod(bad_utf8, 0o600)
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(bad_utf8))
    with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE is not valid UTF-8") as exc_utf8:
        vector.build_embedding_client()
    assert "SECRET_DO_NOT_LEAK" not in str(exc_utf8.value)

    # Multi-line / internal whitespace / control chars / non-ASCII — secret never echoed
    for bad_secret in (
        "tok_first_line\ntok_second_line",
        "tok_first\rtok_second",
        "tok with spaces",
        "tok\x00null",
        "tok_日本語",
    ):
        bad_f = _write_private_key(tmp_path / "bad_hdr.key", bad_secret + "\n")
        monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(bad_f))
        with pytest.raises(ValueError, match="CPERSONA_EMBEDDING_API_KEY_FILE.*HTTP header") as exc_hdr:
            vector.build_embedding_client()
        assert bad_secret not in str(exc_hdr.value)


def test_key_file_preserves_trust_env_ssl_cert_and_localhost_direct_mounts(tmp_path: Path, monkeypatch):
    """Reading the key from a file must not alter EmbeddingClient's trust_env or localhost mounts."""
    key_file = _write_private_key(tmp_path / "embed.key", "tok_local_direct_12345\n")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:8401/embed")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")

    captured: dict = {}
    orig_async_client = httpx.AsyncClient

    def spy_async_client(*args, **kwargs):
        captured["trust_env"] = kwargs.get("trust_env")
        captured["mounts"] = kwargs.get("mounts")
        captured["auth"] = kwargs.get("auth")
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", spy_async_client)

    async def run():
        client = vector.build_embedding_client()
        assert client is not None
        await client.initialize()
        await client.close()

    asyncio.run(run())
    assert captured["trust_env"] is True
    assert "all://127.0.0.1:8401" in (captured["mounts"] or {})
    assert captured["mounts"]["all://127.0.0.1:8401"] is None
    assert captured["auth"] is not None


def test_unencrypted_warning_counts_key_file(tmp_path: Path, monkeypatch):
    key_file = _write_private_key(tmp_path / "embed.key", "tok_remote_12345\n")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://embed.example.com:8401/embed")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(key_file))

    warning = embedding_service.unencrypted()
    assert warning is not None
    assert "embedding key" in warning


def test_checkup_returns_exit_2_on_invalid_key_file(tmp_path: Path, monkeypatch, capsys):
    from cpersona import checkup, database

    sentinel = object()
    monkeypatch.setattr(database, "SKIP_BOOT_MIGRATIONS", database.SKIP_BOOT_MIGRATIONS)
    monkeypatch.setattr(vector, "_embedding_client", sentinel)
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:8401/embed")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY_FILE", str(tmp_path / "nonexistent.key"))

    code = checkup.main([])
    captured = capsys.readouterr()
    assert code == 2
    assert "CPERSONA_EMBEDDING_API_KEY_FILE" in captured.err
    assert vector._embedding_client is sentinel


def test_the_file_is_read_from_the_environment_and_unset_by_default(monkeypatch):
    import importlib

    try:
        for value, read in ((None, ""), ("/keys/embedding", "/keys/embedding")):
            with monkeypatch.context() as env:
                env.delenv("CPERSONA_EMBEDDING_API_KEY_FILE", raising=False)
                if value is not None:
                    env.setenv("CPERSONA_EMBEDDING_API_KEY_FILE", value)
                assert importlib.reload(config).EMBEDDING_API_KEY_FILE == read
    finally:
        importlib.reload(config)
