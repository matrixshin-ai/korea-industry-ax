import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_vault_export as cve


def kst(y, m, d, h=15):
    return datetime(y, m, d, h, 0, tzinfo=cve.KST)


def run(day, conclusion="success", created=10, rid=1, event="workflow_run"):
    return {"id": rid, "kst_date": day, "event": event, "conclusion": conclusion, "created": created}


def test_parse_created_reads_only_export_full_job():
    log = ("export-summary\tExport\t2026-10-09T01:33Z Export done (mode=summary): 5 created, 0 skipped\n"
           "export-full\tExport\t2026-10-09T01:33Z Export done (mode=full): 78 created, 27 skipped (already exported)\n")
    assert cve.parse_created(log) == 78


def test_parse_created_missing_returns_none():
    assert cve.parse_created("export-full\tCheckout\tThe process '/usr/bin/git' failed with exit code 2\n") is None


def test_two_healthy_days_no_alert():
    # 2026-10-09 is a Friday
    alert, judged, _ = cve.evaluate([run("2026-10-09"), run("2026-10-08")], kst(2026, 10, 9))
    assert not alert
    assert judged == ["2026-10-09", "2026-10-08"]


def test_two_consecutive_zero_or_failed_days_alert():
    runs = [run("2026-10-09", created=0), run("2026-10-08", conclusion="failure", created=None)]
    alert, _, _ = cve.evaluate(runs, kst(2026, 10, 9))
    assert alert


def test_skipped_and_missing_days_count_as_bad():
    # update.yml failed on 10-09 (export skipped), nothing ran on 10-08
    alert, _, _ = cve.evaluate([run("2026-10-09", conclusion="skipped", created=None)], kst(2026, 10, 9))
    assert alert


def test_only_one_bad_day_no_alert():
    alert, _, _ = cve.evaluate([run("2026-10-09", created=0), run("2026-10-08")], kst(2026, 10, 9))
    assert not alert


def test_same_day_rerun_with_files_makes_day_healthy():
    # 2026-09-28 incident: morning run created 0 (stale checkout), manual rerun created 84
    runs = [run("2026-09-28", created=0, rid=1), run("2026-09-28", created=84, rid=2, event="workflow_dispatch"),
            run("2026-09-27", created=0, rid=3)]
    alert, _, status = cve.evaluate(runs, kst(2026, 9, 28))
    assert status["2026-09-28"] is True
    assert not alert


def test_sunday_is_skipped_when_judging():
    # 2026-10-05 is Monday: judged days are Mon 10-05 and Sat 10-03 (Sun 10-04 has no collection)
    alert, judged, _ = cve.evaluate([run("2026-10-05"), run("2026-10-03")], kst(2026, 10, 5))
    assert judged == ["2026-10-05", "2026-10-03"]
    assert not alert


def test_today_excluded_before_cutoff_when_not_yet_exported():
    # 08:00 KST Friday - today's run may still be pending, so judge Thu + Wed instead
    alert, judged, _ = cve.evaluate([run("2026-10-08"), run("2026-10-07")], kst(2026, 10, 9, 8))
    assert judged == ["2026-10-08", "2026-10-07"]
    assert not alert


def test_today_included_before_cutoff_once_it_already_succeeded():
    _, judged, _ = cve.evaluate([run("2026-10-09"), run("2026-10-08")], kst(2026, 10, 9, 11))
    assert judged[0] == "2026-10-09"


def _gh_run(rid, created, updated=None, conclusion="success", status="completed"):
    return {"databaseId": rid, "createdAt": created, "updatedAt": updated or created,
            "status": status, "conclusion": conclusion}


# 2026-12-02 incident: update 65 finished 17:05 UTC, no export until after the next update
UPDATES = [_gh_run(64, "2026-12-01T10:04:58Z", "2026-12-01T10:13:44Z"),
           _gh_run(65, "2026-12-02T16:56:31Z", "2026-12-02T17:05:34Z"),
           _gh_run(66, "2026-12-03T21:05:11Z", "2026-12-03T21:16:06Z")]
EXPORTS = [_gh_run(1, "2026-12-01T10:13:48Z"), _gh_run(2, "2026-12-03T21:16:10Z")]


def _missing(updates, exports, now):
    missing, covered = cve.find_missing_exports(updates, exports, cve.parse_time(now))
    return [u["databaseId"] for u in missing], covered


def test_single_missing_export_is_found_even_after_next_update():
    assert _missing(UPDATES, EXPORTS, "2026-12-04T00:00:00Z") == ([65], {64, 66})


def test_missing_export_waits_for_grace_period():
    assert _missing(UPDATES[:2], EXPORTS[:1], "2026-12-02T20:05:00Z") == ([], {64})
    assert _missing(UPDATES[:2], EXPORTS[:1], "2026-12-02T20:06:00Z") == ([65], {64})


def test_late_manual_export_before_next_update_counts():
    exports = EXPORTS + [_gh_run(3, "2026-12-03T01:00:00Z")]
    assert _missing(UPDATES, exports, "2026-12-04T00:00:00Z") == ([], {64, 65, 66})


def test_skipped_export_and_failed_update():
    skipped = EXPORTS + [_gh_run(3, "2026-12-02T17:05:40Z", conclusion="skipped")]
    assert _missing(UPDATES, skipped, "2026-12-04T00:00:00Z")[0] == [65]
    failed = [dict(u, conclusion="failure") if u["databaseId"] == 65 else u for u in UPDATES]
    assert _missing(failed, EXPORTS, "2026-12-04T00:00:00Z")[0] == []


def test_missing_issue_opens_once_and_closes_when_covered(monkeypatch):
    calls, issues, exports = [], [], EXPORTS[:1]

    def fake_gh(*args, repo=None):
        if args[:2] == ("run", "list"):
            return cve.json.dumps(UPDATES[:2] if cve.UPDATE_WORKFLOW in args else exports)
        if args[:2] == ("issue", "list"):
            return cve.json.dumps(issues)
        calls.append(args[1])
        if args[1] == "create":
            issues.append({"number": 7, "title": args[args.index("--title") + 1], "state": "OPEN"})
        return "https://example.com/7"

    monkeypatch.setattr(cve, "gh", fake_gh)
    monkeypatch.setattr(cve.subprocess, "run", lambda *a, **k: None)
    now = cve.parse_time("2026-12-02T21:00:00Z")
    cve.check_missing("o/r", now, "https://github.com", False)
    cve.check_missing("o/r", now, "https://github.com", False)
    assert calls == ["create"]
    exports = EXPORTS[:1] + [_gh_run(3, "2026-12-02T22:00:00Z")]
    cve.check_missing("o/r", now, "https://github.com", False)
    assert calls == ["create", "close"]
