"""Journal uploads and request validation."""

import io

import pytest
from werkzeug.datastructures import FileStorage

from app.modules.journal.storage import JournalStorage
from app.storage import MAX_ATTACHMENT_SIZE, SnapshotStorage
from tests.conftest import post_bounded_upload


@pytest.fixture
def journal_client(tmp_path, make_config, make_app, builtin_module_loader_factory):
    """Client for the journal routes with one entry; returns (client, journal storage, entry id)."""
    db_path = str(tmp_path / "journal.db")
    manager = make_config()
    app = make_app(
        config_manager=manager,
        storage=SnapshotStorage(db_path),
        module_loader_factory=builtin_module_loader_factory(manager),
    )
    journal = JournalStorage(db_path)
    entry_id = journal.save_entry("2026-01-01", "Outage", "")
    return app.test_client(), journal, entry_id


def _upload(client, entry_id, content, mime_type, name="file.bin"):
    return client.post(
        f"/api/journal/{entry_id}/attachments",
        data={"file": (io.BytesIO(content), name, mime_type)},
        content_type="multipart/form-data",
    )


@pytest.mark.parametrize(("mime_type", "content"), [
    ("image/png", b"\x89PNG\r\n\x1a\n" + bytes(16)),
    ("image/jpeg", b"\xff\xd8\xff\xe0" + bytes(16)),
    ("image/gif", b"GIF87a" + bytes(16)),
    ("image/gif", b"GIF89a" + bytes(16)),
    ("image/webp", b"RIFF\x10\x00\x00\x00WEBPVP8 " + bytes(16)),
    ("application/pdf", b"%PDF-1.7\n"),
    ("text/plain", b"modem log"),
])
def test_upload_accepts_content_matching_the_declared_type(journal_client, mime_type, content):
    client, journal, entry_id = journal_client

    resp = _upload(client, entry_id, content, mime_type)

    assert resp.status_code == 201
    assert journal.get_attachment(resp.get_json()["id"])["data"] == content


@pytest.mark.parametrize(("mime_type", "content"), [
    ("image/png", b"<html><script>alert(1)</script></html>"),
    ("image/png", b"\x89PNG"),
    ("image/jpeg", b"\x89PNG\r\n\x1a\n" + bytes(16)),
    ("image/gif", b"GIF88a" + bytes(16)),
    ("image/webp", b"RIFF\x10\x00\x00\x00WAVEfmt " + bytes(16)),
    ("application/pdf", b"<svg onload=alert(1)>"),
    ("application/pdf", b""),
])
def test_upload_rejects_content_not_matching_the_declared_type(journal_client, mime_type, content):
    client, journal, entry_id = journal_client

    resp = _upload(client, entry_id, content, mime_type)

    assert (resp.status_code, resp.get_json()) == (400, {"error": "File content does not match declared type"})
    assert journal.get_attachment_count(entry_id) == 0


def test_types_without_a_known_signature_are_refused():
    from app.modules.journal.routes import _matches_declared_type

    assert not _matches_declared_type(b"\x00\x00\x00\x1cftypavif", "image/avif")


def test_upload_rejects_types_outside_the_allow_list(journal_client):
    client, _, entry_id = journal_client

    resp = _upload(client, entry_id, b"<html></html>", "text/html")

    assert (resp.status_code, resp.get_json()) == (400, {"error": "File type not allowed"})


def test_upload_is_read_only_up_to_the_limit(journal_client):
    client, journal, entry_id = journal_client

    resp, reads = post_bounded_upload(client, f"/api/journal/{entry_id}/attachments", {
        "file": FileStorage(io.BytesIO(b"%PDF-" + bytes(MAX_ATTACHMENT_SIZE)), "big.pdf", content_type="application/pdf"),
    })

    assert (resp.status_code, resp.get_json()) == (400, {"error": "File too large (max 10 MB)"})
    assert reads == [MAX_ATTACHMENT_SIZE + 1]
    assert journal.get_attachment_count(entry_id) == 0


@pytest.mark.parametrize(("method", "path"), [
    ("post", "/api/journal"), ("put", "/api/journal/{entry}"), ("post", "/api/journal/import/confirm"),
    ("delete", "/api/journal/batch"), ("post", "/api/journal/unassign"), ("post", "/api/incidents"),
    ("put", "/api/incidents/{incident}"), ("post", "/api/incidents/{incident}/assign"),
])
def test_malformed_json_gets_a_json_error(journal_client, method, path):
    client, journal, entry_id = journal_client
    incident_id = journal.save_incident(name="Outage", start_date="2026-01-01")

    resp = getattr(client, method)(
        path.format(entry=entry_id, incident=incident_id), data="{not json", content_type="application/json",
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"]


@pytest.mark.parametrize(("valid", "expected"), [
    ("", (400, {"error": "No valid IDs"})),
    (", {entry}.0", (200, {"deleted": 1})),
], ids=["only-invalid", "whole-float"])
def test_batch_delete_ignores_ids_that_are_not_whole_numbers(journal_client, valid, expected):
    client, journal, entry_id = journal_client
    ids = "true, 1.5, NaN, Infinity, -Infinity, 1e300, 9223372036854775808, \"1\"" + valid.format(entry=entry_id)

    resp = client.delete("/api/journal/batch", data=f'{{"ids": [{ids}]}}', content_type="application/json")

    assert (resp.status_code, resp.get_json()) == expected
    assert (journal.get_entry(entry_id) is None) is (expected[0] == 200)
