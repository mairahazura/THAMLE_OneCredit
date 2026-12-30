"""The API the portal calls. Needs `just up`.

Most tests store hand-made vectors, so the expected ranking is known exactly. The last one
loads the real feed with the real model and checks the README's example page.
"""

import hashlib
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import DEFAULT_LIMIT, create_app
from app.consumer import handle_message
from app.db import store_embedding, upsert_event
from app.embeddings import DIMENSIONS, Embedder
from app.events import Event

FEED = Path(__file__).parent.parent / "data" / "feed.jsonl"
T0 = datetime(2026, 8, 14, tzinfo=UTC)


@pytest.fixture
def client(conn, test_database_url):
    with TestClient(create_app(test_database_url)) as client:  # `with` runs startup/shutdown
        yield client


def direction(angle: float) -> list[float]:
    """A unit vector at `angle` radians in the first two dimensions: easy-to-predict similarity."""
    return [math.cos(angle), math.sin(angle)] + [0.0] * (DIMENSIONS - 2)


def add(conn, reg: str, angle: float | None, name: str = "", industry: str = "Retail", struck_off: bool = False):
    upsert_event(conn, Event("upsert", reg, T0, name=name or reg, nature_of_business="x", industry=industry, state="Johor"))
    if struck_off:
        upsert_event(conn, Event("struck_off", reg, T0.replace(hour=1)))
    if angle is not None:
        store_embedding(conn, reg, "x", direction(angle))
    conn.commit()


# --- the happy path -------------------------------------------------------------------


def test_returns_the_company_and_its_most_similar_companies_in_order(conn, client):
    add(conn, "SYN-000001", 0.0, name="Kopi Sdn. Bhd.", industry="Food & Beverage")
    add(conn, "SYN-000002", 0.1)
    add(conn, "SYN-000003", 0.3)
    add(conn, "SYN-000004", 0.2)

    response = client.get("/companies/SYN-000001/similar")

    assert response.status_code == 200
    body = response.json()
    assert body["company"] == {
        "registrationNumber": "SYN-000001",
        "name": "Kopi Sdn. Bhd.",
        "industry": "Food & Beverage",
        "state": "Johor",
        "natureOfBusiness": "x",
        "status": "active",
    }
    assert [c["registrationNumber"] for c in body["similar"]] == ["SYN-000002", "SYN-000004", "SYN-000003"]
    card = body["similar"][0]
    assert set(card) == {"registrationNumber", "name", "industry", "state", "similarity"}
    assert card["similarity"] == pytest.approx(0.995, abs=1e-3)  # cos(0.1)


def test_never_recommends_the_company_itself(conn, client):
    add(conn, "SYN-000001", 0.0)
    add(conn, "SYN-000002", 0.0)  # identical vector
    similar = client.get("/companies/SYN-000001/similar").json()["similar"]
    assert [c["registrationNumber"] for c in similar] == ["SYN-000002"]


def test_default_limit_and_limit_parameter(conn, client):
    for i in range(1, 12):
        add(conn, f"SYN-{i:06d}", i / 100)
    assert len(client.get("/companies/SYN-000001/similar").json()["similar"]) == DEFAULT_LIMIT
    assert len(client.get("/companies/SYN-000001/similar?limit=10").json()["similar"]) == 10


def test_ties_are_broken_by_registration_number_so_every_page_load_matches(conn, client):
    add(conn, "SYN-000001", 0.0)
    for reg in ["SYN-000009", "SYN-000005", "SYN-000007", "SYN-000003", "SYN-000002"]:
        add(conn, reg, 0.5)  # all equally similar
    first = client.get("/companies/SYN-000001/similar").json()["similar"]
    assert [c["registrationNumber"] for c in first] == ["SYN-000002", "SYN-000003", "SYN-000005", "SYN-000007"]
    assert client.get("/companies/SYN-000001/similar").json()["similar"] == first


def test_registration_number_is_normalised_like_the_feed(conn, client):
    add(conn, "SYN-000001", 0.0)
    assert client.get("/companies/%20syn-000001%20/similar").status_code == 200


# --- struck off and missing vectors ---------------------------------------------------


def test_struck_off_companies_are_never_recommended(conn, client):
    add(conn, "SYN-000001", 0.0)
    add(conn, "SYN-000002", 0.0, struck_off=True)
    add(conn, "SYN-000003", 0.5)
    similar = client.get("/companies/SYN-000001/similar").json()["similar"]
    assert [c["registrationNumber"] for c in similar] == ["SYN-000003"]


def test_a_struck_off_company_page_still_works(conn, client):
    add(conn, "SYN-000001", 0.0, struck_off=True)
    add(conn, "SYN-000002", 0.1)
    body = client.get("/companies/SYN-000001/similar").json()
    assert body["company"]["status"] == "struck_off"
    assert [c["registrationNumber"] for c in body["similar"]] == ["SYN-000002"]


def test_company_without_a_vector_gets_an_empty_panel_not_an_error(conn, client):
    add(conn, "SYN-000001", None)
    add(conn, "SYN-000002", 0.1)
    response = client.get("/companies/SYN-000001/similar")
    assert response.status_code == 200
    assert response.json()["similar"] == []


def test_companies_without_a_vector_are_not_recommended(conn, client):
    add(conn, "SYN-000001", 0.0)
    add(conn, "SYN-000002", None)
    assert client.get("/companies/SYN-000001/similar").json()["similar"] == []


# --- errors ---------------------------------------------------------------------------


def test_unknown_company_is_404(conn, client):
    response = client.get("/companies/SYN-999999/similar")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "company_not_found"


@pytest.mark.parametrize("reg", ["hello", "SYN-12", "123456"])
def test_malformed_registration_number_is_422(conn, client, reg):
    response = client.get(f"/companies/{reg}/similar")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_registration_number"


@pytest.mark.parametrize("limit", ["0", "21", "lots"])
def test_bad_limit_is_422_in_the_same_error_format(conn, client, limit):
    response = client.get(f"/companies/SYN-000001/similar?limit={limit}")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


def test_database_down_is_503_and_fast():
    unreachable = "postgresql://postgres:postgres@localhost:1/companies"  # nothing listens on port 1
    with TestClient(create_app(unreachable)) as client:
        started = time.monotonic()
        response = client.get("/companies/SYN-000001/similar")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "unavailable"
        assert time.monotonic() - started < 5
        assert client.get("/healthz").status_code == 503


def test_healthz(conn, client):
    assert client.get("/healthz").json() == {"status": "ok"}


# --- the real feed, the real model ----------------------------------------------------


def test_readme_example_and_latency_on_the_real_feed(conn, client):
    """The README's mock: SYN-001550, a cafe operator, should get Food & Beverage companies."""
    embed = Embedder()
    for line in FEED.read_text(encoding="utf-8").splitlines():
        handle_message(conn, line.encode(), hashlib.sha256(line.encode()).hexdigest(), embed)

    body = client.get("/companies/SYN-001550/similar").json()
    assert body["company"]["name"] == "Sinar Teguh Bakery Sdn. Bhd."
    cards = body["similar"]
    assert cards[0]["registrationNumber"] == "SYN-000539"  # the README's first card, same description
    assert [c["industry"] for c in cards] == ["Food & Beverage"] * DEFAULT_LIMIT, cards

    # "Fast enough to render while the page loads": time 50 different companies.
    regs = [r[0] for r in conn.execute("SELECT registration_number FROM companies ORDER BY 1 LIMIT 50")]
    timings = []
    for reg in regs:
        started = time.perf_counter()
        assert client.get(f"/companies/{reg}/similar").status_code == 200
        timings.append(time.perf_counter() - started)
    assert statistics.median(timings) < 0.1, f"median {statistics.median(timings) * 1000:.0f} ms"

# --- web load ----
def test_home_redirects_to_the_docs(conn, client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/docs"