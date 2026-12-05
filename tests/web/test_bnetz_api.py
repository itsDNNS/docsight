"""Tests for BNetzA-related endpoints."""

import io

import pytest
from werkzeug.datastructures import FileStorage

from app.storage import MAX_ATTACHMENT_SIZE
from tests.conftest import post_bounded_upload

class TestBnetzAPI:
    def test_list_empty(self, storage_client):
        client, _, _ = storage_client
        resp = client.get("/api/bnetz/measurements")
        assert resp.status_code == 200
        assert resp.get_json() == []

    def test_upload_no_file(self, storage_client):
        client, _, _ = storage_client
        resp = client.post("/api/bnetz/upload")
        assert resp.status_code == 400

    @pytest.mark.parametrize(("content", "name", "error"), [
        (b"not;a;measurement", "export.csv", "Could not read CSV. Is it an export of an official BNetzA measurement?"),
        (b"\xff\xfe\x00broken", "export.csv", "Could not read CSV. Is it an export of an official BNetzA measurement?"),
        (b"%PDF-1.4 not a protocol", "protocol.pdf", "Could not read PDF. Is it an official BNetzA measurement protocol?"),
    ], ids=["csv-content", "csv-encoding", "pdf"])
    def test_unreadable_upload_gets_a_fixed_message(self, storage_client, content, name, error):
        client, _, _ = storage_client
        data = {"file": (io.BytesIO(content), name)}
        resp = client.post("/api/bnetz/upload?lang=en", data=data, content_type="multipart/form-data")
        assert (resp.status_code, resp.get_json()) == (400, {"error": error})

    def test_upload_is_read_only_up_to_the_limit(self, storage_client):
        client, _, _ = storage_client

        resp, reads = post_bounded_upload(client, "/api/bnetz/upload", {
            "file": FileStorage(io.BytesIO(b"%PDF-" + bytes(MAX_ATTACHMENT_SIZE)), "big.pdf"),
        })

        assert (resp.status_code, resp.get_json()) == (400, {"error": "File too large (max 10 MB)"})
        assert reads == [MAX_ATTACHMENT_SIZE + 1]

    def test_upload_not_pdf(self, storage_client):
        client, _, _ = storage_client
        data = {"file": (io.BytesIO(b"not a pdf"), "test.pdf", "application/pdf")}
        resp = client.post("/api/bnetz/upload", data=data, content_type="multipart/form-data")
        assert resp.status_code == 400
        assert "PDF" in resp.get_json()["error"]

    def test_upload_and_list(self, storage_client, sample_bnetz_parsed):
        client, _, bnetz_st = storage_client
        # Directly insert via module storage (to avoid needing a real BNetzA PDF)
        parsed = {**sample_bnetz_parsed, "measurements_download": [], "measurements_upload": []}
        bnetz_st.save_bnetz_measurement(parsed, b"%PDF-test")
        resp = client.get("/api/bnetz/measurements")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data) == 1
        assert data[0]["provider"] == "Vodafone"
        assert data[0]["measurements"] == {"download": [], "upload": []}

    def test_pdf_download(self, storage_client):
        client, _, bnetz_st = storage_client
        mid = bnetz_st.save_bnetz_measurement(
            {"date": "2025-01-01", "measurements_download": [], "measurements_upload": []},
            b"%PDF-download-test",
        )
        resp = client.get(f"/api/bnetz/pdf/{mid}")
        assert resp.status_code == 200
        assert resp.data == b"%PDF-download-test"
        assert resp.content_type == "application/pdf"

    def test_pdf_not_found(self, storage_client):
        client, _, _ = storage_client
        resp = client.get("/api/bnetz/pdf/9999")
        assert resp.status_code == 404

    def test_delete(self, storage_client):
        client, _, bnetz_st = storage_client
        mid = bnetz_st.save_bnetz_measurement(
            {"date": "2025-01-01", "measurements_download": [], "measurements_upload": []},
            b"%PDF-delete-test",
        )
        resp = client.delete(f"/api/bnetz/{mid}")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        # Verify deleted
        resp = client.get("/api/bnetz/measurements")
        assert resp.get_json() == []

    def test_delete_not_found(self, storage_client):
        client, _, _ = storage_client
        resp = client.delete("/api/bnetz/9999")
        assert resp.status_code == 404

