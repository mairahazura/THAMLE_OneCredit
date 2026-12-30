"""Embeddings: what text we embed, when we re-embed, and that the real model behaves.

The database tests need `just up`. The real-model tests download the model on first run.
"""

import json

import numpy as np
import pytest

from app.consumer import handle_message
from app.embeddings import DIMENSIONS, Embedder, embedding_text


def body(minutes: int = 0, **data) -> bytes:
    fields = {"companyName": "Kopi Sdn. Bhd.", "natureOfBusiness": "Cafes in Klang Valley", "industry": "F&B"}
    message = {
        "type": "company-upserted",
        "registrationNumber": "SYN-000001",
        "updatedAt": f"2026-08-14T09:{minutes:02d}:00+08:00",
        "data": fields | data,
    }
    return json.dumps(message).encode()


def stored(conn) -> tuple[str | None, bool]:
    text, has_vector = conn.execute(
        "SELECT embedded_text, embedding IS NOT NULL FROM companies WHERE registration_number = 'SYN-000001'"
    ).fetchone()
    return text, has_vector


# --- what we embed ------------------


def test_description_is_embedded():
    assert embedding_text("Kopi Sdn. Bhd.", "Cafes", "F&B") == "Cafes"


def test_without_a_description_fall_back_to_industry_and_name():
    assert embedding_text("Kopi Sdn. Bhd.", None, "F&B") == "F&B Kopi Sdn. Bhd."
    assert embedding_text("Kopi Sdn. Bhd.", None, None) == "Kopi Sdn. Bhd."


def test_nothing_known_means_no_embedding():
    assert embedding_text(None, None, None) is None


# --- when we embed ------------


def test_new_company_gets_a_vector(conn, embed):
    handle_message(conn, body(), "m1", embed)
    assert stored(conn) == ("Cafes in Klang Valley", True)
    assert embed.calls == ["Cafes in Klang Valley"]


def test_vector_is_stored_with_the_right_dimensions(conn, embed):
    handle_message(conn, body(), "m1", embed)
    dims = conn.execute("SELECT vector_dims(embedding) FROM companies").fetchone()[0]
    assert dims == DIMENSIONS


def test_duplicate_message_is_not_embedded_again(conn, embed):
    for _ in range(3):
        handle_message(conn, body(), "m1", embed)
    assert len(embed.calls) == 1


def test_changed_description_is_embedded_again(conn, embed):
    handle_message(conn, body(0), "m1", embed)
    handle_message(conn, body(5, natureOfBusiness="Bakery in Shah Alam"), "m2", embed)
    assert stored(conn) == ("Bakery in Shah Alam", True)
    assert embed.calls == ["Cafes in Klang Valley", "Bakery in Shah Alam"]


def test_name_only_update_keeps_the_vector_without_re_embedding(conn, embed):
    handle_message(conn, body(0), "m1", embed)
    handle_message(conn, body(5, companyName="Kopi Baru", natureOfBusiness=None, industry=None), "m2", embed)
    assert stored(conn) == ("Cafes in Klang Valley", True)
    assert len(embed.calls) == 1


def test_company_with_no_text_is_stored_without_a_vector(conn, embed):
    message = json.dumps({"type": "company-upserted", "registrationNumber": "SYN-000001", "data": "junk"})
    handle_message(conn, message.encode(), "m1", embed)
    assert stored(conn) == (None, False)
    assert embed.calls == []


# --- the real model -----------------


@pytest.fixture(scope="module")
def model() -> Embedder:
    return Embedder()


def cosine(a: list[float], b: list[float]) -> float:
    a, b = np.array(a), np.array(b)
    return float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))


def test_real_model_gives_384_dimensions(model):
    assert len(model("Cafes in Klang Valley")) == DIMENSIONS


def test_real_model_matches_meaning_across_english_and_malay(model):
    cafe_en = model("Operating cafes and coffee shops in the Klang Valley")
    cafe_ms = model("Kedai kopi dan kafe di Shah Alam")  # Malay: coffee shop and cafe in Shah Alam
    gloves = model("Production of rubber gloves for export")
    assert cosine(cafe_en, cafe_ms) > cosine(cafe_en, gloves) + 0.2
