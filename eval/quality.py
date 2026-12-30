"""How good are the recommendations? An offline evaluation on the companies in the database.

Run `just eval` after the consumer has loaded the feed. Prints Markdown tables for DESIGN.md.

There are no click logs yet, so `industry` is the stand-in for "a good recommendation":
a card in the same industry as the page counts as relevant. That is a weak label (a cafe
and a palm-oil plantation are both "food" to a buyer, and some industries are missing), so
read the numbers as a comparison between options, not as absolute quality.

1. Model comparison: each candidate model embeds every description; we look at each
   company's nearest neighbours by exact cosine similarity.
   - "same industry": share of the top-k neighbours in the same industry.
   - "...different text": the same, but ignoring neighbours with the exact same
     description. The synthetic feed reuses descriptions a lot (174 distinct texts for
     2,000 companies), and identical text is trivially similar, so this is the honest number.
   - "Malay finds English": share of Malay-description companies with at least one
     same-industry English neighbour in the top k (cross-language matching).
2. Index check: does pgvector's approximate HNSW index, through the API's own query,
   return cards as close as an exact search would?
"""

import random
import re

import numpy as np
import psycopg

from app.api import CANDIDATES_PER_RESULT, SIMILAR_SQL
from app.db import database_url
from app.embeddings import MODEL_NAME, Embedder

CANDIDATE_MODELS = ["BAAI/bge-small-en-v1.5", MODEL_NAME]  # README's suggestion, and ours
K = 4  # cards in the panel
INDEX_SAMPLE = 200  # companies to compare against exact search

# A crude detector, good enough to split the feed: common Malay words in these descriptions.
MALAY_WORDS = re.compile(
    r"\b(dan|di|untuk|perkhidmatan|kedai|pengeluaran|kerja-kerja|pembangunan|jualan|"
    r"mengusahakan|pembekal|perunding|syarikat|pusat|ladang|hotel butik)\b",
    re.IGNORECASE,
)


def load_companies(conn: psycopg.Connection) -> list[tuple[str, str, str]]:
    """(registration number, description, industry) for active companies we can judge."""
    return conn.execute(
        "SELECT registration_number, nature_of_business, industry FROM companies"
        " WHERE status = 'active' AND nature_of_business IS NOT NULL AND industry IS NOT NULL"
        " ORDER BY registration_number"
    ).fetchall()


def unit(rows: np.ndarray) -> np.ndarray:
    return rows / np.linalg.norm(rows, axis=1, keepdims=True)


def top_k(vectors: np.ndarray, k: int, exclude: np.ndarray) -> np.ndarray:
    """Indices of each row's k nearest rows by cosine similarity, never itself or `exclude`d."""
    similarity = vectors @ vectors.T
    similarity[exclude] = -np.inf
    np.fill_diagonal(similarity, -np.inf)
    return np.argsort(-similarity, axis=1, kind="stable")[:, :k]


def compare_models(companies: list[tuple[str, str, str]]) -> None:
    texts = np.array([c[1] for c in companies])
    industries = np.array([c[2] for c in companies])
    malay = np.array([bool(MALAY_WORDS.search(t)) for t in texts])
    same_text = texts[:, None] == texts[None, :]
    nothing = np.zeros_like(same_text)

    print(f"{len(companies)} companies, {len(set(texts))} distinct descriptions, {malay.sum()} in Malay\n")
    print(f"| Model | Same industry @{K} | ...different text | ...Malay, different text | Malay finds English @{K} |")
    print("|---|---|---|---|---|")
    for name in CANDIDATE_MODELS:
        model = Embedder(name)
        vectors = unit(np.array([model(t) for t in texts]))
        all_hits = industries[top_k(vectors, K, nothing)] == industries[:, None]
        nn = top_k(vectors, K, same_text)
        hits = industries[nn] == industries[:, None]
        english_hit = (hits & ~malay[nn])[malay].any(axis=1)
        print(
            f"| `{name}` | {all_hits.mean():.1%} | {hits.mean():.1%} | {hits[malay].mean():.1%} | {english_hit.mean():.1%} |"
        )
    print()


def check_index(conn: psycopg.Connection) -> None:
    """Compare the API's (HNSW) answer with an exact search over the stored vectors."""
    rows = conn.execute(
        "SELECT registration_number, embedding::text FROM companies"
        " WHERE status = 'active' AND embedding IS NOT NULL ORDER BY registration_number"
    ).fetchall()
    regs = [r[0] for r in rows]
    vectors = unit(np.array([[float(x) for x in r[1].strip("[]").split(",")] for r in rows]))
    position = {reg: i for i, reg in enumerate(regs)}

    hits = total = 0
    for reg in random.Random(0).sample(regs, min(INDEX_SAMPLE, len(regs))):
        exact = vectors @ vectors[position[reg]]
        exact[position[reg]] = -np.inf
        kth_best = np.sort(exact)[-K]
        with conn.transaction():
            conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(max(40, K * CANDIDATES_PER_RESULT)),))
            cards = conn.execute(
                SIMILAR_SQL, {"registration_number": reg, "limit": K, "candidates": K * CANDIDATES_PER_RESULT}
            ).fetchall()
        # A card counts if it is at least as close as the k-th exact neighbour. Comparing
        # distances, not identities, because many companies tie exactly.
        hits += sum(1 for card in cards if exact[position[card[0]]] >= kth_best - 1e-6)
        total += K
    print(f"| Index check | Value |\n|---|---|\n| Companies sampled | {min(INDEX_SAMPLE, len(regs))} |")
    print(f"| Cards as close as exact search (recall@{K}) | {hits / total:.1%} |\n")


def main() -> None:
    with psycopg.connect(database_url()) as conn:
        companies = load_companies(conn)
        if not companies:
            raise SystemExit("No companies yet: run `just consume` and `just publish` first.")
        compare_models(companies)
        check_index(conn)


if __name__ == "__main__":
    main()
