import importlib.util
import json
import pathlib
import sys


MODULE_PATH = pathlib.Path(__file__).parents[1] / "scripts" / "configure_cron_job_org.py"
SPEC = importlib.util.spec_from_file_location("configure_cron_job_org", MODULE_PATH)
assert SPEC and SPEC.loader
cron = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cron
SPEC.loader.exec_module(cron)


class FakeClient:
    def __init__(self, jobs=None):
        self.jobs = list(jobs or [])
        self.created = []
        self.updated = []

    def list_jobs(self):
        return self.jobs

    def create_job(self, payload):
        self.created.append(payload)
        return 1000 + len(self.created)

    def update_job(self, job_id, payload):
        self.updated.append((job_id, payload))


def test_all_jobs_have_exact_independent_schedules():
    jobs = cron.select_jobs("all")
    assert len(jobs) == 8
    assert len({job.title for job in jobs}) == 8
    for job in jobs:
        payload = cron.build_payload(job, "github-secret")
        schedule = payload["schedule"]
        assert schedule["timezone"] == job.timezone
        assert schedule["hours"] == [job.hour]
        assert schedule["minutes"] == [job.minute]
        assert all(0 <= day <= 6 for day in schedule["wdays"])
        assert payload["requestMethod"] == 1


def test_us_paper_and_kr_journal_match_the_console_schedule():
    paper = cron.build_payload(cron.PAPER_JOBS[1], "secret")
    assert paper["schedule"]["timezone"] == "America/New_York"
    assert (paper["schedule"]["hours"], paper["schedule"]["minutes"]) == ([9], [5])
    assert json.loads(paper["extendedData"]["body"])["inputs"] == {"market": "us"}

    journal = cron.build_payload(cron.JOURNAL_JOBS[3], "secret")
    assert journal["schedule"]["timezone"] == "Asia/Seoul"
    assert (journal["schedule"]["hours"], journal["schedule"]["minutes"]) == ([22], [0])
    assert json.loads(journal["extendedData"]["body"])["inputs"] == {
        "market": "kr", "journalSession": "AFTER_CLOSE_TRADE",
    }


def test_existing_us_schedule_keeps_its_job_and_disables_legacy_duplicate():
    us = cron.PAPER_JOBS[1]
    prior_winter, prior_summer = us.legacy_titles
    client = FakeClient([
        {"title": prior_summer, "jobId": 5, "enabled": True},
        {"title": prior_winter, "jobId": 6, "enabled": True},
    ])

    assert cron.upsert_jobs(client, (us,), "secret") == (0, 1)
    assert client.updated[0][0] == 6
    assert client.updated[0][1]["title"] == us.title
    assert client.updated[1] == (5, {"enabled": False})
    assert client.created == []

    migrated = FakeClient([
        {"title": us.title, "jobId": 6, "enabled": True},
        {"title": prior_summer, "jobId": 5, "enabled": False},
    ])
    assert cron.upsert_jobs(migrated, (us,), "secret") == (0, 1)
    assert [job_id for job_id, _ in migrated.updated] == [6]


def test_upsert_creates_missing_and_updates_exact_title(capsys):
    existing = {"title": cron.JOURNAL_JOBS[0].title, "jobId": 42}
    client = FakeClient([existing, {"title": "Unrelated", "jobId": 7}])
    sleeps = []

    created, updated = cron.upsert_jobs(
        client,
        cron.JOURNAL_JOBS[:3],
        "do-not-print-this-token",
        sleep=sleeps.append,
    )

    assert (created, updated) == (2, 1)
    assert [item[0] for item in client.updated] == [42]
    assert len(client.created) == 2
    assert sleeps == [cron.CREATE_INTERVAL_SECONDS]
    assert "do-not-print-this-token" not in capsys.readouterr().out


def test_dry_run_does_not_mutate_or_sleep():
    client = FakeClient()
    sleeps = []
    created, updated = cron.upsert_jobs(
        client,
        cron.PAPER_JOBS,
        "secret",
        dry_run=True,
        sleep=sleeps.append,
    )
    assert (created, updated) == (2, 0)
    assert client.created == []
    assert client.updated == []
    assert sleeps == []


def test_duplicate_managed_title_fails_closed():
    title = cron.PAPER_JOBS[0].title
    client = FakeClient([{"title": title, "jobId": 1}, {"title": title, "jobId": 2}])
    try:
        cron.upsert_jobs(client, cron.PAPER_JOBS[:1], "secret")
    except cron.CronJobOrgError as exc:
        assert "duplicate existing jobs" in str(exc)
    else:
        raise AssertionError("duplicate title should fail closed")


def test_main_requires_both_secrets(monkeypatch, capsys):
    monkeypatch.delenv("CRON_JOB_ORG_API_KEY", raising=False)
    monkeypatch.delenv("MONE_CRON_GITHUB_TOKEN", raising=False)
    assert cron.main(["--dry-run"]) == 2
    error = capsys.readouterr().err
    assert "CRON_JOB_ORG_API_KEY" in error
    assert "MONE_CRON_GITHUB_TOKEN" in error
