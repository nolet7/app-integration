"""Landing-zone sources: a local folder and a Cloud Storage bucket, each export processed once."""
from __future__ import annotations

import json
import shutil

import httpx

from app.connectors.exports import ExportFolderSource, GcsExportSource, build_marketing_source
from app.connectors.marketing import MarketingFileSource
from app.sync.engine import SyncEngine
from tests.conftest import DAY1, DAY2, crm_leads_with_external_id, set_faults


def test_folder_source_processes_each_file_once(tmp_path, store, adapter, crm_app):
    landing = tmp_path / "landing"
    landing.mkdir()
    shutil.copy(DAY1, landing / "export-2026-12-14.json")
    src = ExportFolderSource(landing, store)
    engine = SyncEngine(store, adapter, src)
    first = engine.run("outbound")
    assert first["details"]["outbound"]["lead"]["succeeded"] == 26
    assert src.fetch() == []                      # already processed
    shutil.copy(DAY2, landing / "export-2026-12-15.json")
    second = engine.run("outbound")
    assert second["details"]["outbound"]["lead"]["succeeded"] >= 3
    assert len(crm_leads_with_external_id(crm_app)) == 29


def test_folder_source_keeps_files_with_failures_for_retry(tmp_path, store, adapter, crm_app, settings):
    landing = tmp_path / "landing"
    landing.mkdir()
    shutil.copy(DAY1, landing / "a.json")
    src = ExportFolderSource(landing, store)
    settings.max_attempts = 1
    set_faults(crm_app, server_error=1.0)
    SyncEngine(store, adapter, src).run("outbound")
    set_faults(crm_app, server_error=0)
    assert len(src.fetch()) == 31                 # not acknowledged: will be retried
    SyncEngine(store, adapter, src).run("outbound")
    assert len(crm_leads_with_external_id(crm_app)) == 26


def test_gcs_source_lists_downloads_and_tracks_generations(store):
    day1 = json.loads(DAY1.read_text())
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer gcs-token"
        path = request.url.path
        if path.endswith("/b/landing/o") and "alt" not in request.url.params:
            if "pageToken" not in request.url.params:
                return httpx.Response(200, json={"items": [{"name": "exports/day1.json", "generation": "11"}],
                                                 "nextPageToken": "p2"})
            return httpx.Response(200, json={"items": [{"name": "exports/readme.txt", "generation": "1"}]})
        if request.url.params.get("alt") == "media":
            assert "exports%2Fday1.json" in str(request.url)
            return httpx.Response(200, json=day1)
        return httpx.Response(404)

    class Tokens:
        def access_token(self):
            return "gcs-token"

    src = GcsExportSource("gs://landing/exports/", store, httpx.Client(transport=httpx.MockTransport(handler)), Tokens())
    assert len(src.fetch()) == 31
    src.ack()
    assert src.fetch() == []
    assert any(r.url.params.get("pageToken") == "p2" for r in calls)


def test_source_spec_parsing(store, tmp_path):
    assert isinstance(build_marketing_source("", str(DAY1), store), MarketingFileSource)
    assert isinstance(build_marketing_source(f"dir:{tmp_path}", "", store), ExportFolderSource)
    assert isinstance(build_marketing_source("gs://b/p", "", store), GcsExportSource)
