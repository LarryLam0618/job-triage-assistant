"""Job-alert email parsing, ingestion, snippet upgrade and read-only IMAP fetch."""

from __future__ import annotations

import shutil
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.main import create_app
from app.services.alert_ingest import _quote_mailbox, fetch_alert_emails
from app.services.email_alerts import parse_alert_email, resolve_job_url
from app.services.evaluator import build_fenced_prompt
from app.services.worker import DeferredEvalError

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "alert_emails"
API_KEY = "test-secret-api-key-1234"


async def _offline_eval(job: dict[str, Any]) -> dict[str, Any]:
    """Never call Gemini in tests: park every job until far in the future."""
    raise DeferredEvalError("offline test", retry_at=datetime(2999, 1, 1, tzinfo=UTC))


def _raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _settings(tmp_path: Path, **extra: Any) -> Settings:
    profile_path = tmp_path / "base_profile.yaml"
    shutil.copy2(REPO_ROOT / "config" / "base_profile.example.yaml", profile_path)
    return Settings(
        app_api_key=API_KEY,
        gemini_api_key="dummy-gemini-key",
        sqlite_path=tmp_path / "data" / "jobs.db",
        cv_blob_dir=tmp_path / "data" / "cv_blobs",
        backup_dir=tmp_path / "data" / "backups",
        profile_path=profile_path,
        email_poll_minutes=0,
        **extra,
    )


def test_resolve_job_url_unwraps_tracking_redirects() -> None:
    assert resolve_job_url("https://www.linkedin.com/comm/jobs/view/123/?trackingId=x") == (
        "linkedin",
        "123",
        "https://www.linkedin.com/jobs/view/123",
    )
    wrapped = "https://t.example/c?u=https%3A%2F%2Fhk.jobsdb.com%2Fjob%2F555%3Fref%3Da"
    assert resolve_job_url(wrapped) == ("jobsdb", "555", "https://hk.jobsdb.com/job/555")
    assert resolve_job_url("https://t.example/opaque/abc") is None
    assert resolve_job_url("mailto:someone@example.com") is None


def test_parse_linkedin_alert() -> None:
    parsed = parse_alert_email(_raw("linkedin.eml"))
    assert parsed.sender == "linkedin.com"
    assert parsed.message_id == "<alert-linkedin-001@linkedin.com>"
    assert parsed.unresolved_links == 0
    first, second = parsed.jobs
    assert (first.source, first.platform_job_id) == ("linkedin", "4012345678")
    assert first.title == "Junior Backend Engineer"
    assert first.company == "Harbour AI Ltd"
    assert "Hybrid" in first.snippet and "Actively recruiting" not in first.snippet
    assert second.title == "Software Engineer (Python)"
    assert second.company == "Victoria FinTech"


def test_parse_jobsdb_alert_prefers_html_and_counts_unreadable_links() -> None:
    parsed = parse_alert_email(_raw("jobsdb.eml"))
    assert parsed.sender == "e.jobsdb.com"
    assert [(j.platform_job_id, j.title, j.company) for j in parsed.jobs] == [
        ("81234567", "Python Developer", "Kowloon Cloud Ltd"),
        ("81234568", "Backend Engineer (Junior)", "Peak Payments"),
    ]
    assert "FastAPI" in parsed.jobs[0].snippet
    assert parsed.unresolved_links == 1  # the opaque "Data Engineer" link


def test_parse_plain_text_indeed_alert() -> None:
    parsed = parse_alert_email(_raw("indeed.eml"))
    assert [(j.platform_job_id, j.title) for j in parsed.jobs] == [
        ("a1b2c3d4e5f6", "Full Stack Developer"),
        ("f6e5d4c3b2a1", "Frontend Engineer - Sai Ying Pun Studio"),
    ]
    assert parsed.jobs[0].company == "Lantau Labs - Hong Kong"
    assert parsed.jobs[0].url == "https://hk.indeed.com/viewjob?jk=a1b2c3d4e5f6"


def test_snippet_prompt_is_cautious() -> None:
    from app.config import load_base_profile

    profile = load_base_profile(REPO_ROOT / "config" / "base_profile.example.yaml")
    system, _, _ = build_fenced_prompt("Title: Dev\nCompany: X", profile, snippet_only=True)
    assert "job-alert email snippet" in system
    full, _, _ = build_fenced_prompt("Title: Dev\nCompany: X", profile)
    assert "snippet" not in full


class FakeIMAP:
    """Minimal imaplib stand-in recording what the fetcher asks for."""

    instances: list[FakeIMAP] = []

    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.calls: list[tuple] = []
        self.messages = {b"7": _raw("linkedin.eml"), b"9": _raw("jobsdb.eml")}
        FakeIMAP.instances.append(self)

    def login(self, user: str, password: str) -> tuple:
        self.calls.append(("login", user, password))
        return "OK", [b""]

    def select(self, mailbox: str, readonly: bool = False) -> tuple:
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"2"]

    def uid(self, command: str, *args: Any) -> tuple:
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            domain = args[-1].strip('"')
            hits = {"linkedin.com": b"7", "jobsdb.com": b"9"}.get(domain, b"")
            return "OK", [hits]
        uid = args[0]
        return "OK", [(b"%s (BODY[] {123}" % uid, self.messages[uid]), b")"]

    def logout(self) -> tuple:
        self.calls.append(("logout",))
        return "BYE", [b""]


def test_fetch_is_read_only_and_filters_by_sender(tmp_path: Path) -> None:
    FakeIMAP.instances.clear()
    settings = _settings(
        tmp_path, imap_user="me@gmail.com", imap_password="app-pass", imap_folder="Job Alerts"
    )
    raws = fetch_alert_emails(settings, since=date(2026, 11, 20), imap_factory=FakeIMAP)
    assert len(raws) == 2
    calls = FakeIMAP.instances[0].calls
    assert ("select", '"Job Alerts"', True) in calls
    fetches = [c for c in calls if c[:2] == ("uid", "FETCH")]
    assert fetches and all(c[-1] == "(BODY.PEEK[])" for c in fetches)
    assert ("uid", "SEARCH", None, "SINCE", "20-Nov-2026", "FROM", '"linkedin.com"') in calls
    assert calls[-1] == ("logout",)
    assert _quote_mailbox("INBOX") == "INBOX"


async def test_imap_check_upload_dedup_and_snippet_upgrade(tmp_path: Path) -> None:
    settings = _settings(tmp_path, imap_user="me@gmail.com", imap_password="app-pass")
    app = create_app(settings=settings, eval_handler=_offline_eval)
    async with app.router.lifespan_context(app):
        app.state.alert_poller.imap_factory = FakeIMAP
        repo = app.state.repo
        transport = httpx.ASGITransport(app=app)
        headers = {"X-API-Key": API_KEY}
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            first = (await c.post("/api/alerts/check", headers=headers)).json()
            assert (first["emails_new"], first["jobs_new"], first["unresolved_links"]) == (2, 4, 1)
            again = (await c.post("/api/alerts/check", headers=headers)).json()
            assert (again["emails_already_seen"], again["jobs_new"]) == (2, 0)

            # Uploads accept any sender; the Indeed email adds two jobs.
            files = [("files", ("indeed.eml", _raw("indeed.eml"), "message/rfc822"))]
            up = (await c.post("/api/alerts/import", headers=headers, files=files)).json()
            assert (up["emails_new"], up["jobs_new"]) == (1, 2)

            items, total = await repo.list_jobs(extraction_method="email_alert")
            assert total == 6
            job = next(i for i in items if i["platform_job_id"] == "4012345678")
            assert job["company"] == "Harbour AI Ltd"

            # Capturing the full posting replaces the snippet and re-queues evaluation.
            full_text = "Junior Backend Engineer. " + "Python FastAPI SQLite Docker. " * 20
            capture = await c.post(
                "/api/jobs/capture",
                headers=headers,
                json={
                    "source": "linkedin",
                    "raw_url": "https://www.linkedin.com/jobs/view/4012345678/?trk=public",
                    "title": "Junior Backend Engineer",
                    "company": "Harbour AI",
                    "cleaned_text": full_text,
                    "extraction_method": "json_ld",
                },
            )
            assert capture.status_code == 202
            assert capture.json()["duplicate_status"] == "upgraded_from_alert"
            detail = await repo.get_job_detail(job["id"])
            assert detail["extraction_method"] == "json_ld"
            assert detail["cleaned_jd_text"].startswith("Junior Backend Engineer.")
            assert detail["company"] == "Harbour AI"

            repeat = await c.post(
                "/api/jobs/capture",
                headers=headers,
                json={
                    "source": "linkedin",
                    "raw_url": "https://www.linkedin.com/jobs/view/4012345678/",
                    "cleaned_text": full_text,
                    "extraction_method": "json_ld",
                },
            )
            assert repeat.status_code == 200
            assert repeat.json()["duplicate_status"] == "exact_duplicate"

            status = (await c.get("/api/alerts", headers=headers)).json()
            assert status["configured"] is True and status["last_error"] is None
            assert len(status["recent_emails"]) == 3

            page = await c.get("/ui/alerts")
            assert "me***@gmail.com" in page.text and "app-pass" not in page.text
            inbox = await c.get("/?tab=alerts")
            assert "Alert snippet" in inbox.text
            job_page = await c.get(
                f"/ui/jobs/{next(i for i in items if i['source'] == 'indeed')['id']}"
            )
            assert "snippet only" in job_page.text


async def test_alerts_unconfigured_and_ui_import(tmp_path: Path) -> None:
    app = create_app(settings=_settings(tmp_path), eval_handler=_offline_eval)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            assert (
                await c.post("/api/alerts/check", headers={"X-API-Key": API_KEY})
            ).status_code == 409
            page = await c.get("/ui/alerts")
            assert "Connect Gmail" in page.text
            files = [("files", ("linkedin.eml", _raw("linkedin.eml"), "message/rfc822"))]
            denied = await c.post("/ui/alerts/import", files=files)
            assert denied.status_code == 403
            ok = await c.post(
                "/ui/alerts/import",
                files=files,
                headers={"X-CSRF-Token": app.state.ui_csrf_token, "HX-Request": "true"},
            )
            assert ok.status_code == 204
            assert "2+added" in ok.headers["HX-Redirect"] or "2 job" in ok.headers["HX-Redirect"]


async def test_evaluator_marks_snippet_prompt_version(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.config import load_base_profile
    from app.db.database import DEFAULT_MIGRATIONS_DIR, open_db, run_migrations
    from app.db.repositories import JobRepository
    from app.services.evaluator import GeminiEvaluator, JDEvalResult

    settings = _settings(tmp_path)
    profile = load_base_profile(settings.profile_path)

    class Stub:
        def __init__(self) -> None:
            self.system = ""

        async def create_with_completion(self, **kwargs: Any):
            self.system = kwargs["messages"][0]["content"]
            raw = SimpleNamespace(usage_metadata=None)
            return JDEvalResult(tier="Stretch / Ambiguous"), raw

    db = await open_db(settings.sqlite_path)
    try:
        await run_migrations(db, settings.sqlite_path, DEFAULT_MIGRATIONS_DIR)
        stub = Stub()
        evaluator = GeminiEvaluator(
            settings=settings, loaded_profile=profile, repo=JobRepository(db), client=stub
        )
        job = {"cleaned_jd_text": "Title: Dev\nCompany: X", "extraction_method": "email_alert"}
        result = await evaluator.evaluate_job(job)
        assert result["prompt_version"] == "v2-snippet"
        assert "job-alert email snippet" in stub.system
    finally:
        await db.close()
