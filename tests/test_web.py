from fastapi.testclient import TestClient

from jobhunter.web.app import create_app


def make_client(cfg, db):
    return TestClient(create_app(cfg, db))


def seed(db):
    return db.insert_offer({"fingerprint": "f1", "title": "Młodszy prawnik", "company": "Nowak", "url": "https://x/1",
                            "location": "Wrocław", "place": "Wrocław", "distance_km": 25.3,
                            "first_seen": "2026-12-20T10:00:00+00:00", "last_seen": "2026-12-20T10:00:00+00:00",
                            "posted_at": "2026-12-19T10:00:00+00:00", "posted_source": "source",
                            "score": 50, "tags": '["privacy / GDPR"]'})


def test_offer_list_detail_and_status(cfg, db):
    oid = seed(db)
    c = make_client(cfg, db)
    r = c.get("/")
    assert r.status_code == 200 and "Młodszy prawnik" in r.text and "25 km" in r.text
    assert c.get(f"/offers/{oid}").status_code == 200
    c.post(f"/offers/{oid}/status", data={"status": "hidden"})
    assert "Młodszy prawnik" not in c.get("/").text
    assert "Młodszy prawnik" in c.get("/?status=hidden").text
    assert c.get("/?q=prawnik&tag=privacy&max_age=30&sort=fresh&junior=1&own_only=1&mode=remote").status_code == 200


def test_cv_tracking_flow(cfg, db):
    oid = seed(db)
    c = make_client(cfg, db)
    r = c.post(f"/offers/{oid}/apply", data={"sent_at": "2026-12-21", "cv_version": "CV_PL_v2",
                                             "follow_up_at": "2026-12-01"})
    assert r.status_code == 200 and "CV_PL_v2" in r.text and "follow up!" in r.text
    assert db.offer(oid)["status"] == "applied"
    app_id = db.one("SELECT id FROM applications")["id"]
    c.post(f"/applications/{app_id}", data={"status": "interview", "notes": "call Monday"})
    assert db.one("SELECT status FROM applications")["status"] == "interview"
    c.post("/applications", data={"title": "Asystent prawny", "company": "Kowalski", "status": "sent"})
    csv = c.get("/applications.csv").text
    assert "Asystent prawny" in csv and "CV_PL_v2" in csv


def test_sources_page_and_adding_a_career_page(cfg, db):
    c = make_client(cfg, db)
    c.post("/sources", data={"url": "https://boards.greenhouse.io/acme", "company": "Acme"})
    page = c.get("/sources")
    assert page.status_code == 200 and "Acme" in page.text and "greenhouse" in page.text


def test_scan_runs_in_background(cfg, db):
    import time
    done = []

    class FakeScanner:
        def __init__(self, log):
            self.log = log

        def scan(self):
            self.log("scanning")
            done.append(True)

    c = TestClient(create_app(cfg, db, scanner_factory=FakeScanner))
    assert c.post("/scan").status_code == 200
    for _ in range(50):
        if done:
            break
        time.sleep(0.05)
    time.sleep(0.1)
    assert done and "scanning" in c.get("/job/log").text


def test_filter_form_with_empty_number_boxes(cfg, db):
    """Browsers send empty number inputs as "", so the plain Filter button must accept them."""
    client = TestClient(create_app(cfg, db))
    base = "/?q=&status=active&mode=&tag=&sort=score"
    assert client.get(base + "&max_age=&min_score=").status_code == 200
    assert client.get(base + "&max_age=7&min_score=20.5").status_code == 200
    assert client.get(base + "&max_age=abc&min_score=").status_code == 422


def test_pasted_portal_search_is_stored_as_a_portal(cfg, db):
    c = make_client(cfg, db)
    c.post("/sources", data={"url": "https://www.olx.pl/praca/wroclaw/q-prawnik/", "kind": "company"})
    row = db.one("SELECT type, kind FROM custom_sources")
    assert (row["type"], row["kind"]) == ("olx", "portal")


def test_rules_page_shows_the_rules_in_use(cfg, db):
    from html import unescape

    from jobhunter.llm import EXTRACT_SYSTEM, judge_system
    cfg["radius_km"] = 42
    cfg["profile"] = "Looks for <privacy> work & nothing else"
    cfg["keywords"]["exclude"] = ["astronauta"]
    cfg["sources"] = [{"name": "Web", "type": "web_search", "queries": ["praca prawnik Oława"]}]
    c = make_client(cfg, db)
    page = c.get("/rules")
    text = unescape(page.text)
    assert page.status_code == 200 and "<privacy>" not in page.text
    assert judge_system(cfg) in text and EXTRACT_SYSTEM in text
    assert "42 km" in text and "astronauta" in text and "kierowca" not in text
    assert "radca prawny" in text and "praca prawnik Oława" in text  # built-in words, web searches
    assert "Run about 6 web searches" in text and "allowed-tools" not in text
    home = c.get("/").text
    assert "within 42 km" in home and 'href="/rules"' in home


def test_rules_page_with_ai_off_and_flat_field_list(cfg, db):
    cfg["llm"]["enabled"] = False
    cfg["keywords"]["trending"] = ["kosmos"]
    c = make_client(cfg, db)
    page = c.get("/rules").text
    assert "turned off" in page and "kosmos" in page
    assert "the AI is off" in c.get("/").text


def test_offer_list_names_the_portals(cfg, db):
    oid = seed(db)
    c = make_client(cfg, db)
    assert ">x</a>" in c.get("/").text  # no sightings: the offer's own link
    db.add_sighting(oid, "pracuj.pl: prawnik, remote", "portal", "https://www.pracuj.pl/praca/a,oferta,1")
    db.add_sighting(oid, "pracuj.pl: compliance", "portal", "https://www.pracuj.pl/praca/a,oferta,2")
    db.add_sighting(oid, "LinkedIn job alerts", "portal", "https://pl.linkedin.com/jobs/view/1")
    db.add_sighting(oid, "Web", "search", "https://www.nowak-kancelaria.pl/kariera")
    page = c.get("/").text
    assert page.count(">Pracuj.pl</a>") == 1 and 'href="https://www.pracuj.pl/praca/a,oferta,1"' in page
    assert ">LinkedIn</a>" in page and ">nowak-kancelaria.pl</a>" in page


def test_offer_added_by_hand_without_link(cfg, db):
    c = make_client(cfg, db)
    c.post("/offers/manual", data={"title": "Asystent prawny"})
    assert "added by hand" in c.get("/").text
