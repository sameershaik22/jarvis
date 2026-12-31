from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import sqlite

from app.services import export_service


@pytest.mark.parametrize("exporter,extension", [
    (export_service.generate_csv_export, "csv"),
    (export_service.generate_excel_export, "xlsx"),
])
@pytest.mark.parametrize("owned", [False, True])
def test_export_filename_lookup_scopes_task_to_agency(monkeypatch, tmp_path, exporter, extension, owned):
    monkeypatch.setattr(export_service, "get_settings", lambda: SimpleNamespace(exports_dir=tmp_path))
    monkeypatch.setattr(export_service, "query_research_leads", lambda **kwargs: [])
    monkeypatch.setattr(export_service, "compute_dashboard_statistics", lambda *args, **kwargs: {
        key: 0 for key in (
            "linkedin_videos_discovered", "qualified_podcasts", "rejected_videos",
            "hosts_identified", "companies_identified", "emails_discovered",
            "verified_contacts", "pending_manual_reviews",
        )
    })
    db = MagicMock()
    query = db.query.return_value
    query.filter.return_value.first.return_value = SimpleNamespace(search_keyword="Owned Topic") if owned else None

    log = exporter(db, {"research_task_id": 42}, agency_id="agency-a")

    predicates = query.filter.call_args.args
    sql = " ".join(str(p.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})) for p in predicates)
    assert "research_tasks.id = 42" in sql
    assert "research_tasks.agency_id = 'agency-a'" in sql
    assert log.filename.startswith("Jarvis_Owned_Topic_Leads_" if owned else "Jarvis_Podcast_Host_Research_")
    assert log.filename.endswith("." + extension)
    assert (tmp_path / log.filename).is_file()
    assert log.agency_id == "agency-a"
    assert log.export_format == extension
    assert log.record_count == 0
    assert log.status == "completed"
    db.add.assert_called_once_with(log)
    db.commit.assert_called_once()
    db.refresh.assert_called_once_with(log)
