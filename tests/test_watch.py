"""Regression tests. Run with:  python3 -m unittest discover -s tests

No network: every website is faked.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import triage  # noqa: E402
import watch  # noqa: E402

NOW = datetime(2026, 11, 10, 22, 0, tzinfo=timezone.utc)      # Nov 10, 4:00 PM in Chicago


class TopCompanyNames(unittest.TestCase):
    def test_every_top_company_is_watched(self):
        import companies
        names = {c["name"] for v in vars(companies).values() if isinstance(v, list)
                 for c in v if isinstance(c, dict) and "name" in c}
        self.assertEqual(watch.TOP_COMPANIES - names, set())


class Dates(unittest.TestCase):
    def test_unseen_30_day_old_role_is_not_recent(self):
        for mode in ("today", "last_48_hours"):
            self.assertEqual(triage.recency("Posted 30+ Days Ago", mode, NOW), "old")
            self.assertEqual(triage.recency("2026-10-11", mode, NOW), "old")

    def test_no_date_is_unknown_not_recent(self):
        self.assertEqual(triage.recency("", "today", NOW), "unknown")
        self.assertEqual(triage.recency("", "last_48_hours", NOW), "unknown")
        p = {"title": "Mechanical Engineering Intern", "location": "Austin, TX", "posted": "", "id": "1"}
        self.assertEqual(triage.classify(p, "today", NOW), ("review", ["posted date unknown"]))

    def test_newly_discovered_mode_ignores_dates(self):
        self.assertEqual(triage.recency("", "newly_discovered", NOW), "recent")

    def test_utc_after_midnight_is_still_previous_day_in_chicago(self):
        late = datetime(2026, 11, 11, 5, 30, tzinfo=timezone.utc)   # Nov 10, 11:30 PM Chicago
        d = triage.parse_posted("2026-11-11T02:00:00Z", late)       # Nov 10, 8:00 PM Chicago
        self.assertEqual(d["day"].isoformat(), "2026-11-10")
        self.assertEqual(triage.recency("2026-11-11T02:00:00Z", "today", late), "recent")

    def test_offset_is_kept_and_date_only_gets_no_fake_time(self):
        d = triage.parse_posted("2026-11-10T15:46:00-06:00", NOW)
        self.assertEqual(d["precision"], "timestamp")
        self.assertEqual(d["when"].astimezone(timezone.utc).hour, 21)
        for raw in ("2026-11-10", "2026-11-10T00:00:00.000+0000", "Nov 10, 2026", "11/10/26", "11/10/2026"):
            d = triage.parse_posted(raw, NOW)
            self.assertIsNone(d["when"], raw)
            self.assertEqual(d["day"].isoformat(), "2026-11-10")

    def test_successfactors_meta_date_format(self):
        d = triage.parse_posted("Thu Nov 05 08:00:00 UTC 2026", NOW)
        self.assertEqual((d["day"].isoformat(), d["precision"]), ("2026-11-05", "date"))

    def test_window_stretches_back_to_last_successful_read(self):
        from datetime import timedelta
        since = NOW - timedelta(days=4)                      # company unreachable for 4 days
        self.assertEqual(triage.recency("2026-11-07", "last_48_hours", NOW), "old")
        self.assertEqual(triage.recency("2026-11-07", "last_48_hours", NOW, since), "catch-up")
        self.assertEqual(triage.recency("2026-11-07", "today", NOW, since), "catch-up")
        self.assertEqual(triage.recency("2026-11-01", "last_48_hours", NOW, since), "old")
        self.assertEqual(triage.recency("2026-11-07", "last_48_hours", NOW, NOW - timedelta(hours=2)), "old")

    def test_outage_catch_up_goes_to_review_not_a_phone_alert(self):
        from datetime import timedelta
        p = {"title": "Mechanical Engineering Intern", "location": "Austin, TX", "posted": "2026-11-08",
             "id": "1", "since": NOW - timedelta(days=4)}
        bucket, why = triage.classify(p, "today", NOW)
        self.assertEqual(bucket, "review")
        self.assertIn("could not be read", why[0])

    def test_today_mode_is_same_day(self):
        from datetime import timedelta
        self.assertEqual(triage.recency("2026-11-10", "today", NOW), "recent")
        self.assertEqual(triage.recency("2026-11-11", "today", NOW), "recent")     # UTC-stamped date
        self.assertEqual(triage.recency("2026-11-09", "today", NOW), "late")      # review, not alert
        self.assertEqual(triage.recency("2026-11-08", "today", NOW), "old")
        early = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)                  # 2 AM Chicago
        self.assertEqual(triage.recency("2026-11-10", "today", early), "recent")  # late-night post
        ts = lambda h: (NOW - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(triage.recency(ts(20), "today", NOW), "recent")
        self.assertEqual(triage.recency(ts(30), "today", NOW), "late")
        self.assertEqual(triage.recency(ts(50), "today", NOW), "old")

    def test_date_only_in_48_hour_mode_means_today_or_yesterday(self):
        self.assertEqual(triage.recency("2026-11-09", "last_48_hours", NOW), "recent")
        self.assertEqual(triage.recency("2026-11-08", "last_48_hours", NOW), "old")
        self.assertEqual(triage.recency("2026-11-09", "today", NOW), "late")


class Country(unittest.TestCase):
    def test_country_handling(self):
        cases = [("St-Laurent, QC, CAN", "", "non-US"), ("Newmarket, ON, Canada", "", "non-US"),
                 ("Newmarket, ON", "", "non-US"), ("", "", "unknown"),
                 ("Los Angeles, CA, US", "", "US"), ("Costa Mesa, CA", "", "US"),
                 ("Remote - Canada", "", "non-US"), ("Remote", "", "unknown"),
                 ("Toronto", "ca", "non-US"), ("Milton, ON, CA, L9T 0M1", "", "non-US"),
                 ("Milton-ON-L9T-0M1", "", "non-US"), ("Portland, OR", "", "US"), ("Austin", "US", "US"), ("3 Locations", "", "unknown")]
        for loc, country, want in cases:
            self.assertEqual(triage.country_of(loc, country), want, (loc, country))

    def test_unknown_country_goes_to_review_and_foreign_is_skipped(self):
        base = {"title": "Mechanical Engineering Intern", "posted": "Posted Today", "id": "1"}
        self.assertEqual(triage.classify(dict(base, location=""), "today", NOW)[0], "review")
        self.assertEqual(triage.classify(dict(base, location="St-Laurent, QC, CAN"), "today", NOW)[0], "skip")
        self.assertEqual(triage.classify(dict(base, location="Cedar Park, TX"), "today", NOW)[0], "alert")


class Relevance(unittest.TestCase):
    def test_labels(self):
        cases = [("Mechanical Engineering Intern (Summer 2027)", "strong fit"),
                 ("Internship - Propulsion Engineering - Summer 2027", "strong fit"),
                 ("Manufacturing Engineering Intern Summer 2027", "fit"),
                 ("Social Media Engineering Intern (Winter/Spring 2027)", "excluded"),
                 ("Summer 2027 - Process Engineering Intern - MS/PhD", "excluded"),
                 ("Facilities Water Treatment Technician Intern", "excluded"),
                 ("Structural Engineering Intern", "needs review"),
                 ("5G Network Intelligence and Automation Intern", "excluded"),
                 ("Electrical Engineering Intern", "needs review"),
                 ("Supply Chain Intern", "excluded")]
        for title, want in cases:
            self.assertEqual(triage.relevance(title)[0], want, title)

    def test_requirement_flags_are_labels_only(self):
        flags = triage.requirement_flags("Must be a U.S. citizen. Relocation assistance is not provided. "
                                         "Graduation date between December 2027 and June 2028.")
        self.assertIn("citizenship/ITAR stated", flags)
        self.assertTrue(any(f.startswith("graduation:") for f in flags))
        self.assertIn("housing/relocation: unstated", triage.requirement_flags("Design brackets."))

    def test_handled_requisition_is_suppressed_but_other_season_is_kept(self):
        base = {"title": "Mechanical Engineering Intern", "location": "Austin, TX", "posted": "Posted Today"}
        self.assertEqual(triage.classify(dict(base, id="JR1001"), "today", NOW, {"JR1001"})[0], "skip")
        self.assertEqual(triage.classify(dict(base, id="JR1002"), "today", NOW, {"JR1001"})[0], "alert")


class Links(unittest.TestCase):
    def test_job_card_title_is_the_heading_only(self):
        card = ('<a href="/job/camden/intern/1"><h2>Intern, Logistics (Camden, AR)</h2>'
                '<span>Manufacturing|Co Op/Intern</span><span>Camden, AR</span></a>')
        found = watch.links_from(card, "https://careers.example.com", r"/job/")
        self.assertEqual(found[0]["title"], "Intern, Logistics (Camden, AR)")
        self.assertEqual(triage.relevance(found[0]["title"])[0], "excluded")


class Pages(unittest.TestCase):
    def test_200_error_page_is_not_an_open_job(self):
        err = "<html><title>Error</title><body>An error has occurred. The page you requested...</body></html>"
        self.assertNotEqual(triage.page_status(err, "Intern, Electromechanical Design", "15387"), "open")
        ok = "<html><body><h1>Intern, Electromechanical Design</h1> Req 15387 <a>Apply now</a></body></html>"
        self.assertEqual(triage.page_status(ok, "Intern, Electromechanical Design", "15387"), "open")


def run_flow(test, http_fake, companies, runs=1, mode="today"):
    """Run watch.main() against fake sites. Returns (notifications, state dir)."""
    work = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, work, True)
    sent = []
    saved = {k: getattr(watch, k) for k in ("http", "notify", "COMPANIES", "ROOT", "STATE_DIR", "SEEN_FILE",
                                             "RESOLVED_FILE", "STATUS_FILE", "ALERTS_FILE", "REVIEW_FILE", "ROWS_FILE",
                                             "AUDIT_FILE", "ALERT_MODE", "NOTIFY_STATE_FILE", "open_issue")}
    test.addCleanup(lambda: [setattr(watch, k, v) for k, v in saved.items()])
    watch.http = http_fake
    watch.notify = lambda title, msg, click=None, **k: sent.append((title, msg, click, k)) or True
    test.issues = []
    watch.open_issue = lambda title, body: test.issues.append((title, body)) or True
    watch.COMPANIES = companies
    watch.ROOT, watch.STATE_DIR = work, os.path.join(work, "state")
    watch.SEEN_FILE = os.path.join(watch.STATE_DIR, "seen.json")
    watch.RESOLVED_FILE = os.path.join(watch.STATE_DIR, "resolved.json")
    watch.STATUS_FILE = os.path.join(work, "STATUS.md")
    watch.ROWS_FILE = os.path.join(watch.STATE_DIR, "status_rows.json")
    watch.ALERTS_FILE = os.path.join(work, "ALERTS.md")
    watch.REVIEW_FILE = os.path.join(work, "REVIEW.md")
    watch.AUDIT_FILE = os.path.join(watch.STATE_DIR, "alerts.jsonl")
    watch.NOTIFY_STATE_FILE = os.path.join(watch.STATE_DIR, "notify.json")
    watch.ALERT_MODE = mode
    argv, sys.argv = sys.argv, ["watch.py"]
    test.addCleanup(setattr, sys, "argv", argv)
    return sent, work


def not_found(url):
    raise urllib.error.HTTPError(url, 404, "nf", {}, None)


WD = dict(name="Acme Space", careers="x", group="g", ats=("workday", "https://acme.wd1.myworkdayjobs.com/Ext"))


class Flow(unittest.TestCase):
    def workday(self, rounds):
        """rounds: list of job lists; self.round picks which one the fake site serves."""
        self.round = 0

        def fake(url, data=None, headers=None, method=None, as_json=True):
            if url.endswith("/wday/cxs/acme/Ext/jobs"):
                jobs = rounds[self.round] if data["offset"] == 0 else []
                return {"total": len(jobs), "jobPostings": jobs}
            if "/wday/cxs/acme/Ext/job/" in url:
                path = url.split("/wday/cxs/acme/Ext")[1]
                j = next(j for j in rounds[self.round] if j["externalPath"] == path)
                return {"jobPostingInfo": {"title": j["title"], "jobReqId": j["bulletFields"][0],
                                           "startDate": j.get("startDate", ""),
                                           "country": {"descriptor": "United States of America"},
                                           "location": j["locationsText"],
                                           "jobDescription": "<p>Design parts. Must be a U.S. citizen.</p>"}}
            not_found(url)
        return fake

    @staticmethod
    def job(req, title, path, posted="Posted 30+ Days Ago", start=""):
        return {"title": title, "externalPath": path, "locationsText": "Cedar Park, TX",
                "postedOn": posted, "bulletFields": [req], "startDate": start}

    def test_first_scan_is_silent_then_new_recent_role_alerts(self):
        today = datetime.now(timezone.utc).astimezone(triage.LOCAL_TZ).strftime("%Y-%m-%d")
        old = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        new = self.job("JR1002", "Internship - Propulsion Engineering - Summer 2027", "/job/TX/Prop_JR1002",
                       "Posted Today", today)
        sent, work = run_flow(self, self.workday([[old], [old, new]]), [WD])
        watch.main()
        self.assertEqual(sent, [])                              # silent seed
        self.round = 1
        watch.main()
        self.assertEqual(len(sent), 1)
        self.assertIn("Propulsion", sent[0][0])
        self.assertIn("ID JR1002", sent[0][1])
        self.assertIn("citizenship/ITAR stated", sent[0][1])
        audit = [json.loads(l) for l in open(os.path.join(work, "state", "alerts.jsonl"))]
        self.assertEqual(audit[0]["decision"], "alert")
        self.assertEqual(audit[0]["posted_day_local"], today)
        self.assertEqual(audit[0]["country"], "US")

    def test_unseen_old_role_does_not_alert(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        b = self.job("JR1003", "Internship - Structures - Spring 2027", "/job/TX/Struct_JR1003", start="2026-10-01")
        sent, _ = run_flow(self, self.workday([[a], [a, b]]), [WD])
        watch.main(); self.round = 1; watch.main()
        self.assertEqual(sent, [])

    def test_same_requisition_with_new_path_title_and_date_is_not_new(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        a2 = self.job("JR1001", "Internship - Mechanical Design Engineering - Spring 2027", "/job/TX/MechDes_JR1001-1",
                      "Posted Today", "2026-11-10")
        sent, work = run_flow(self, self.workday([[a], [a2]]), [WD], mode="newly_discovered")
        watch.main(); self.round = 1; watch.main()
        self.assertEqual(sent, [])
        ids = json.load(open(os.path.join(work, "state", "seen.json")))["Acme Space"]["ids"]
        self.assertEqual(list(ids), ["JR1001"])
        self.assertIn("/job/TX/Mech_JR1001", ids["JR1001"]["aliases"])
        self.assertIn("updated_seen", ids["JR1001"])

    def test_requisition_moved_from_spring_to_summer_alerts_once(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        a2 = self.job("JR1001", "Internship - Mechanical Engineering - Summer 2027", "/job/TX/Mech_JR1001")
        sent, _ = run_flow(self, self.workday([[a], [a2], [a2]]), [WD])
        watch.main(); self.round = 1; watch.main()
        self.assertEqual(len(sent), 1)
        self.assertIn("Same posting, new term", sent[0][1])
        self.round = 2; watch.main()
        self.assertEqual(len(sent), 1)                          # not repeated

    def test_term_change_after_a_gap_goes_to_review(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        a2 = self.job("JR1001", "Internship - Mechanical Engineering - Summer 2027", "/job/TX/Mech_JR1001")
        sent, work = run_flow(self, self.workday([[a], [a2]]), [WD])
        watch.main()
        seen = json.load(open(watch.SEEN_FILE))
        seen["Acme Space"]["ids"]["JR1001"]["last_seen"] = "2026-10-01"   # not on the last read
        json.dump(seen, open(watch.SEEN_FILE, "w"))
        self.round = 1; watch.main()
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("To review"))
        self.assertIn("old title was not on the previous read", sent[0][1])

    def test_workday_rate_limit_is_not_a_company_failure(self):
        def limited(url, data=None, headers=None, method=None, as_json=True):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        many = [dict(WD, name=f"Co {i}", ats=("workday", f"https://co{i}.wd1.myworkdayjobs.com/Ext"))
                for i in range(5)]
        sent, work = run_flow(self, limited, many)
        real_sleep, watch.time.sleep = watch.time.sleep, lambda s: None
        self.addCleanup(setattr, watch.time, "sleep", real_sleep)
        self.addCleanup(watch._WD.update, {"blocked": False, "requests": 0, "limited": 0, "deadline": None})
        watch.main()
        self.assertEqual(sent, [])                               # no "check broken" spam
        with open(os.path.join(work, "state", "resolved.json")) as f:
            res = json.load(f)
        self.assertTrue(all(v["status"] == "blocked" and v.get("fails", 0) == 0 for v in res.values()))
        self.assertTrue(os.path.exists(os.path.join(work, ".workday_blocked")))

    def test_retry_pass_reads_only_refused_companies_and_keeps_status(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        ok_site = self.workday([[a]])
        state = {"limited": True}

        def fake(url, data=None, headers=None, method=None, as_json=True):
            if "acme" in url and state["limited"]:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            if "acme" in url:
                return ok_site(url, data, headers, method, as_json)
            if url.endswith("/boards/other/jobs"):
                return {"jobs": []}
            not_found(url)
        other = dict(name="Other Co", careers="x", group="g", ats=("greenhouse", "other"))
        sent, work = run_flow(self, fake, [WD, other])
        saved = (watch.WD_TIME_BUDGET, dict(watch._WD))
        self.addCleanup(lambda: (setattr(watch, "WD_TIME_BUDGET", saved[0]), watch._WD.update(saved[1])))
        watch.WD_TIME_BUDGET = 0
        watch._WD.update(blocked=False, deadline=None)
        watch.main()
        self.assertEqual(open(os.path.join(work, ".blocked_count")).read(), "1")
        state["limited"] = False
        watch.WD_TIME_BUDGET = 600
        watch._WD.update(blocked=False, deadline=None)
        sys.argv = ["watch.py", "--retry-blocked"]
        watch.main()
        status = open(watch.STATUS_FILE).read()
        self.assertIn("Working: 2 of 2 companies", status)          # Other Co kept from the full pass
        self.assertEqual(open(os.path.join(work, ".blocked_count")).read(), "0")

    def test_workday_refusal_is_retried_and_then_succeeds(self):
        n = {"calls": 0}
        job = self.job("JR3001", "Mechanical Engineering Intern", "/job/TX/M_JR3001", "Posted Today")

        def flaky(url, data=None, headers=None, method=None, as_json=True):
            n["calls"] += 1
            if n["calls"] % 2:                                   # every other request is refused
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return {"total": 1, "jobPostings": [job]}
        real_sleep, watch.time.sleep = watch.time.sleep, lambda s: None
        self.addCleanup(setattr, watch.time, "sleep", real_sleep)
        self.addCleanup(watch._WD.update, {"blocked": False, "requests": 0, "limited": 0, "deadline": None})
        real, watch._workday_full_scan_due = watch._workday_full_scan_due, lambda t: False
        self.addCleanup(setattr, watch, "_workday_full_scan_due", real)
        saved = watch.http
        watch.http = flaky
        self.addCleanup(setattr, watch, "http", saved)
        self.assertEqual([p["id"] for p in watch.fetch_workday(WD["ats"][1])], ["JR3001"])

    def test_workday_recent_scan_stops_at_old_postings(self):
        calls = []
        old_jobs = [self.job(f"JR{2000 + i}", f"Engineer {i}", f"/job/TX/E_{i}", "Posted 9 Days Ago") for i in range(20)]

        def fake(url, data=None, headers=None, method=None, as_json=True):
            calls.append((data or {}).get("searchText"))
            return {"total": 500, "jobPostings": old_jobs}
        real, watch._workday_full_scan_due = watch._workday_full_scan_due, lambda t: False
        self.addCleanup(setattr, watch, "_workday_full_scan_due", real)
        saved = watch.http
        watch.http = fake
        self.addCleanup(setattr, watch, "http", saved)
        watch.fetch_workday(WD["ats"][1])
        self.assertEqual(calls, [""])                            # one request, no keyword scan

    def test_old_state_keyed_by_path_is_recognised_after_upgrade(self):
        a = self.job("JR1001", "Internship - Mechanical Engineering - Spring 2027", "/job/TX/Mech_JR1001")
        sent, work = run_flow(self, self.workday([[a]]), [WD], mode="newly_discovered")
        os.makedirs(os.path.join(work, "state"))
        json.dump({"Acme Space": {"seeded": True, "fp": [watch.SEARCH_VERSION, "workday", WD["ats"][1]],
                                  "ids": {"/job/TX/Mech_JR1001": {"title": "x", "first_seen": "2026-11-01 00:00 UTC"}}}},
                  open(os.path.join(work, "state", "seen.json"), "w"))
        watch.main()
        self.assertEqual(sent, [])
        ids = json.load(open(os.path.join(work, "state", "seen.json")))["Acme Space"]["ids"]
        self.assertEqual(ids["JR1001"]["first_seen"], "2026-11-01 00:00 UTC")     # first_seen preserved

    def test_greenhouse_updated_today_without_first_published_goes_to_review(self):
        self.round = 0
        today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        jobs = [[{"id": 1, "title": "Mechanical Engineering Intern", "absolute_url": "https://x/1",
                  "location": {"name": "Hawthorne, CA"}, "updated_at": today}],
                [{"id": 1, "title": "Mechanical Engineering Intern", "absolute_url": "https://x/1",
                  "location": {"name": "Hawthorne, CA"}, "updated_at": today},
                 {"id": 2, "title": "Propulsion Engineering Intern", "absolute_url": "https://x/2",
                  "location": {"name": "Hawthorne, CA"}, "updated_at": today}]]

        def fake(url, data=None, headers=None, method=None, as_json=True):
            if url.endswith("/boards/acme/jobs"):
                return {"jobs": jobs[self.round]}
            if "/boards/acme/jobs/" in url:
                return {"title": "Propulsion Engineering Intern", "content": "Build engines.", "updated_at": today}
            not_found(url)
        gh = dict(name="Acme Rockets", careers="x", group="g", ats=("greenhouse", "acme"))
        sent, work = run_flow(self, fake, [gh], mode="today")
        watch.main(); self.round = 1; watch.main()
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("To review"))
        self.assertIn("posted date unknown", sent[0][1])
        audit = [json.loads(l) for l in open(os.path.join(work, "state", "alerts.jsonl"))]
        self.assertIsNone(audit[0]["posted_day_local"])
        self.assertEqual(audit[0]["updated_raw"], today)

    def test_successfactors_error_page_uses_official_localized_link(self):
        self.round = 0
        today = datetime.now(timezone.utc).astimezone(triage.LOCAL_TZ).strftime("%b %d, %Y")
        base = "https://jobs.acme.com"
        seed = {"id": 100, "title": "Quality Intern", "urlTitle": "Quality-Intern"}
        new = {"id": 15387, "title": "Intern, Mechanical Design", "urlTitle": "Intern-Mechanical-Design"}
        good = (f'<html><link rel="canonical" href="{base}/job/Intern-Mechanical-Design/15387-en_US/">'
                f'<h1>Intern, Mechanical Design</h1><span class="jobGeoLocation">Wichita, KS, US</span>'
                f'<meta itemprop="datePosted" content="{today}"><a>Apply now</a></html>')

        def fake(url, data=None, headers=None, method=None, as_json=True):
            if url.endswith("/services/recruiting/v1/jobs"):
                items = [seed] if self.round == 0 else [seed, new]
                return {"jobSearchResult": [{"response": j} for j in items] if data["pageNumber"] == 0 else []}
            if url == f"{base}/job/Intern-Mechanical-Design/15387/":
                return "<html><title>Error</title>An error has occurred.</html>", url   # HTTP 200 error page
            if url == f"{base}/job/Intern-Mechanical-Design/15387-en_US/":
                return good, url
            not_found(url)
        sf = dict(name="Acme Jets", careers="x", group="g", ats=("successfactors", base))
        sent, _ = run_flow(self, fake, [sf], mode="today")
        watch.main(); self.round = 1; watch.main()
        self.assertEqual(len(sent), 1)
        self.assertIn("Mechanical Design", sent[0][0])
        self.assertEqual(sent[0][2], f"{base}/job/Intern-Mechanical-Design/15387-en_US/")
        self.assertIn("Wichita, KS, US [US]", sent[0][1])


class RefreshedDates(unittest.TestCase):
    """AMETEK, Nov 21 2026: SuccessFactors re-dated October roles to "today". The checker had
    never recorded them (it read only the newest 50 results), so they were alerted as new."""
    BASE = "https://jobs.ametek.com"

    def site(self, rounds):
        today = datetime.now(timezone.utc).astimezone(triage.LOCAL_TZ).strftime("%a %b %d 08:00:00 UTC %Y")

        def fake(url, data=None, headers=None, method=None, as_json=True):
            if url.endswith("/services/recruiting/v1/jobs"):
                if data["keywords"] != "intern" or data["pageNumber"] != 0:
                    return {"jobSearchResult": []}
                return {"jobSearchResult": [{"response": dict(j, unifiedStandardStart=today,
                                                              jobLocationShort=["Kent, OH, US"])}
                                            for j in rounds[self.round]]}
            m = [j for j in rounds[self.round] if url.startswith(f"{self.BASE}/job/{j['urlTitle']}/{j['id']}")]
            if m:
                return (f"<html><h1>{m[0]['title']}</h1><span class='jobGeoLocation'>Kent, OH, US</span>"
                        f"<a>Apply now</a></html>", url)
            not_found(url)
        return fake

    def test_ametek_kent_redated_roles_do_not_alert(self):
        from datetime import timedelta
        self.round = 0
        known = [{"id": 1451884200, "title": "Engineering Intern", "urlTitle": "Engineering-Intern"},
                 {"id": 1452079200, "title": "Manufacturing Engineer Spring Intern", "urlTitle": "Mfg"}]
        redated = [{"id": 1443123800, "title": "Mechanical Engineering Intern - Summer 2027", "urlTitle": "Kent-ME-Summer"},
                   {"id": 1443124800, "title": "Mechanical Engineering Intern - Spring 2027", "urlTitle": "Kent-ME-Spring"}]
        sf = dict(name="AMETEK", careers="x", group="g", ats=("successfactors", self.BASE))
        sent, work = run_flow(self, self.site([known, known + redated]), [sf])
        watch.main()
        seen = json.load(open(watch.SEEN_FILE))
        week_ago = (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%d %H:%M UTC")
        for rec in seen["AMETEK"]["ids"].values():
            rec["first_seen"] = week_ago
        json.dump(seen, open(watch.SEEN_FILE, "w"))
        self.round = 1
        watch.main()
        self.assertFalse([t for t, *_ in sent if not t.startswith("To review")], sent)   # no phone alert
        audit = {a["id"]: a for a in map(json.loads, open(watch.AUDIT_FILE))}
        for rid in ("1443123800", "1443124800"):
            self.assertEqual(audit[rid]["decision"], "review")
            self.assertTrue(any("older role" in r for r in audit[rid]["decision_reasons"]), audit[rid])

    def test_genuinely_new_successfactors_role_still_alerts(self):
        from datetime import timedelta
        self.round = 0
        known = [{"id": 1451884200, "title": "Engineering Intern", "urlTitle": "Engineering-Intern"},
                 {"id": 1452079200, "title": "Manufacturing Engineer Spring Intern", "urlTitle": "Mfg"}]
        new = [{"id": 1453000100, "title": "Mechanical Engineering Intern - Summer 2027", "urlTitle": "Kent-ME"}]
        sf = dict(name="AMETEK", careers="x", group="g", ats=("successfactors", self.BASE))
        sent, _ = run_flow(self, self.site([known, known + new]), [sf])
        watch.main()
        seen = json.load(open(watch.SEEN_FILE))
        for rec in seen["AMETEK"]["ids"].values():
            rec["first_seen"] = (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%d %H:%M UTC")
        json.dump(seen, open(watch.SEEN_FILE, "w"))
        self.round = 1
        watch.main()
        self.assertEqual(len(sent), 1)
        self.assertIn("Mechanical Engineering Intern - Summer 2027", sent[0][0])

    def test_reposted_role_with_same_title_goes_to_review(self):
        from datetime import timedelta
        old = {"title": "Mechanical Engineering Intern - Summer 2027", "location": "Kent, OH"}
        ids = {"111": {"title": old["title"], "loc": "Kent, OH",
                       "first_seen": (NOW - timedelta(days=30)).strftime("%Y-%m-%d %H:%M UTC")}}
        p = dict(old, id="222")
        self.assertTrue(watch.older_evidence("lever", p, ids, {"222"}, NOW))
        self.assertFalse(watch.older_evidence("lever", p, ids, {"111", "222"}, NOW))  # both open: 2 openings

    def test_one_company_cannot_borrow_another_companys_job_site(self):
        cos = [dict(name="Gentherm", careers="https://gentherm.com/careers/"),
               dict(name="Modine", careers="https://www.modine.com/careers/")]
        site = ["successfactors", "https://careers.gentherm.com"]
        resolved = {"Gentherm": {"ats": site}, "Modine": {"ats": site}}
        watch._ATS_OWNER.clear(); watch._ATS_OWNER.update(watch.ats_owners(cos, resolved))
        self.addCleanup(watch._ATS_OWNER.clear)
        self.assertEqual(watch._foreign("Modine", site), "Gentherm")
        self.assertIsNone(watch._foreign("Gentherm", site))
        r = watch.check(cos[1], resolved)
        self.assertEqual((r["status"], r.get("drop_cache")), ("unresolved", True))


class Delivery(unittest.TestCase):
    """Dec 7 2026: Firefly's Summer 2027 drop was detected within ~20 minutes, but went out
    as ordinary pushes among routine ones and was not seen until the next day."""

    def site(self, rounds):
        def fake(url, data=None, headers=None, method=None, as_json=True):
            if "/wday/cxs/" in url and url.endswith("/jobs"):
                return {"total": len(rounds[self.round]), "jobPostings": rounds[self.round]}
            m = [j for j in rounds[self.round] if url.endswith(j["externalPath"])]
            if m:
                return {"jobPostingInfo": {"title": m[0]["title"], "jobReqId": m[0]["bulletFields"][0],
                                           "startDate": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                                           "country": {"descriptor": "United States of America"},
                                           "location": "Cedar Park, TX", "jobDescription": "Apply"}}
            not_found(url)
        return fake

    def job(self, req, title):
        return {"title": title, "externalPath": f"/job/Cedar-Park-TX/{req}", "postedOn": "Posted Today",
                "locationsText": "Cedar Park, TX", "bulletFields": [req]}

    def test_firefly_drop_is_urgent_and_opens_an_issue(self):
        self.round = 0
        old = self.job("JR100180", "Internship - Mechanical Engineering - Spring 2027")
        new = [self.job("JR100507", "Internship - Mechanical Engineering - Summer 2027"),
               self.job("JR100483", "Internship - Engine Test - Summer 2027"),
               self.job("JR100505", "Internship - Supply Chain - Summer 2027")]
        ff = dict(name="Firefly Aerospace", careers="x", group="g",
                  ats=("workday", "https://fireflyspace.wd115.myworkdayjobs.com/Firefly"))
        sent, _ = run_flow(self, self.site([[old], [old] + new]), [ff])
        watch.main()
        self.round = 1
        watch.main()
        title, body, click, kw = sent[0]
        self.assertTrue(title.startswith("FIREFLY AEROSPACE: 2 new internships"), title)
        self.assertEqual(kw.get("priority"), "urgent")
        self.assertTrue(kw.get("email"))
        self.assertIn("Mechanical Engineering - Summer 2027", body)
        self.assertNotIn("Supply Chain", body)
        self.assertEqual(len(self.issues), 1)
        self.assertTrue(all(k.get("priority") == "high" for *_, k in sent[1:3]))

    def test_review_digest_is_batched(self):
        sent, work = run_flow(self, lambda *a, **k: not_found(a[0]), [])
        os.makedirs(watch.STATE_DIR, exist_ok=True)
        watch.save(watch.NOTIFY_STATE_FILE, {"pending_review": ["X: y (z)"], "last_review_digest": time.time()})
        watch.main()
        self.assertFalse([t for t, *_ in sent if t.startswith("To review")])
        watch.save(watch.NOTIFY_STATE_FILE, {"pending_review": ["X: y (z)"], "last_review_digest": 0})
        watch.main()
        self.assertTrue([t for t, *_ in sent if t.startswith("To review")])


class CompanyList(unittest.TestCase):
    def test_every_entry_is_usable_and_no_two_companies_share_a_job_board(self):
        from companies import COMPANIES
        names = [c["name"] for c in COMPANIES]
        self.assertEqual(sorted(names), sorted(set(names)))
        owners = {}
        for c in COMPANIES:
            self.assertTrue(c["careers"].startswith("https://"), c["name"])
            ats = c.get("ats")
            if not ats or ats[0] == "none":
                continue
            self.assertIn(ats[0], watch.FETCHERS, c["name"])
            key = json.dumps(ats).lower()
            self.assertNotIn(key, owners, f"{c['name']} and {owners.get(key)} share a board")
            owners[key] = c["name"]


class JobBoardsAndTitles(unittest.TestCase):
    def test_emerging_talent_program_is_not_mistaken_for_hr(self):
        t = "Emerging Talent - Mechanical/Aerospace Engineering Internship"
        self.assertEqual(triage.relevance(t)[0], "strong fit")
        self.assertTrue(watch.is_engineering(t))
        self.assertEqual(triage.relevance("Talent Acquisition Intern")[0], "excluded")

    def test_titles_without_a_field_go_to_review(self):
        for t in ("Internship 2027", "2027 Summer Intern", "Summer 2027 Internship", "Co-Op - Fall 2027"):
            self.assertEqual(triage.relevance(t)[0], "needs review", t)
        for t in ("Finance Intern, Summer 2027", "Accounting Co-op", "Sommelier Intern 2027", "Summer 2027"):
            self.assertEqual(triage.relevance(t)[0], "excluded", t)

    def test_pinpoint_list_is_read_and_date_comes_from_the_job_page(self):
        url = "https://acme.pinpointhq.com/en/postings/abc"
        page = ('<h1>Propulsion Test Engineering Intern</h1><a>Apply now</a>'
                '<script>{"datePosted":"2026-11-10T15:00:00+00:00","addressCountry":"US"}</script>')

        def fake(u, *a, **k):
            if u.endswith("postings.json"):
                return {"data": [{"id": "7", "title": "Propulsion Test Engineering Intern ", "url": url,
                                  "location": {"city": "Redondo Beach", "province": "California"}}]}
            return page, url
        saved, watch.http = watch.http, fake
        try:
            p = watch.fetch_pinpoint("acme")[0]
            self.assertEqual(p["location"], "Redondo Beach, California")
            p = watch.enrich("pinpoint", p)
        finally:
            watch.http = saved
        self.assertEqual(p["status"], "open")
        self.assertEqual(triage.classify(p, "today", NOW)[0], "alert")


class PublicListFallback(unittest.TestCase):
    def setUp(self):
        self.http, self.rows = watch.http, watch._PUBLIC_LIST["rows"]
        watch._PUBLIC_LIST["rows"] = None

    def tearDown(self):
        watch.http, watch._PUBLIC_LIST["rows"] = self.http, self.rows

    def check(self, fake):
        watch.http = fake
        return watch.check({"name": "Rivian", "careers": "https://rivian.com/careers",
                            "ats": ("jibe", "https://careers.rivian.com")}, {})

    def test_blocked_jibe_site_is_read_from_the_public_list(self):
        def fake(url, *a, **k):
            if url != watch.PUBLIC_LIST_URL:
                raise TimeoutError("timed out")
            row = {"company_name": "Rivian", "active": True, "title": "Mechanical Engineering Intern",
                   "url": "https://careers.rivian.com/jobs/41266?icims=1", "locations": ["Irvine, CA"],
                   "date_posted": 1797983976}
            return [row, dict(row, active=False, url="https://careers.rivian.com/jobs/1"),
                    dict(row, company_name="Rivian and Volkswagen Group Technologies")]
        r = self.check(fake)
        self.assertEqual((r["status"], r["ats"][0]), ("ok", "jibe"))    # same system: no re-seeding
        self.assertEqual([j["id"] for j in r["jobs"]], ["41266"])
        self.assertEqual(r["jobs"][0]["date_source"], "public_list")

    def test_working_jibe_site_is_preferred(self):
        def fake(url, *a, **k):
            self.assertNotEqual(url, watch.PUBLIC_LIST_URL)
            return {"jobs": [{"data": {"req_id": "7", "slug": "7", "title": "Test Intern"}}], "totalCount": 1}
        self.assertEqual([j["id"] for j in self.check(fake)["jobs"]], ["7"])

if __name__ == "__main__":
    unittest.main()
