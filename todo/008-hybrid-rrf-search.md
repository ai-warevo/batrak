# 008 — `notekeeper_mcp`: RRF hybrid retrieval (pgvector + tsvector)

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullet 2: "`asyncpg` repository implementing … RRF hybrid search"), implementing **FR-A3** (`docs/ARCHITECTURE.md`) and `docs/DATABASE.md` §4.
Single outcome: one `hybrid_search()` call that fuses cosine-similarity and full-text rankings into `SearchHit` rows, with the exact limits `docs/MCP_CONTRACT.md` §1 demands.

## Dependencies
`002-core-models-and-errors.md` (`SearchHit`), `006-mcp-settings-compose-and-schema.md`, `007-embedding-client-and-incremental-sync.md`

## Files to Create / Modify
* Modify: `src/notekeeper_mcp/storage/repository.py` (append; total must stay ≤ 300 lines)
* Create: `tests/mcp/test_008_hybrid_search.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Signature
```python
async def hybrid_search(
    pool: asyncpg.Pool,
    query_vec: list[float],
    query_text: str,
    *,
    tag: str = "",
    folder: str = "",
    limit: int = 5,
) -> list[SearchHit]:
```
`query_vec` is already embedded by the caller (`"search_query: " + query`, task 007). This function does **no** HTTP — it is pure SQL.

### 2. Limit clamping — implement exactly this
```python
def clamp_limit(limit: int, lo: int = 1, hi: int = 10) -> int:
    """docs/MCP_CONTRACT.md §1: limit is clamped to 1..10."""
    return max(lo, min(hi, int(limit)))
```
`search_vault` must clamp **before** querying: the doc says *default 5, max 10*, so `limit=999` returns 10 rows, not 999.

### 3. The SQL (this is the query — copy it verbatim)
This was validated against a real `pgvector/pgvector:pg17` instance: it runs, fuses correctly, and honours both filters.

```sql
WITH q AS (
    SELECT websearch_to_tsquery('russian', $2) || websearch_to_tsquery('english', $2) AS tsq
),
vec AS (
    SELECT nc.id, row_number() OVER (ORDER BY nc.embedding <=> $1::vector) AS rn
    FROM note_chunks nc, q
    WHERE ($3 = '' OR nc.tags @> ARRAY[$3])
      AND ($4 = '' OR nc.file_path LIKE $4 || '%')
    ORDER BY nc.embedding <=> $1::vector
    LIMIT 20
),
fts AS (
    SELECT nc.id, row_number() OVER (ORDER BY ts_rank_cd(nc.fts_vector, q.tsq) DESC) AS rn
    FROM note_chunks nc, q
    WHERE nc.fts_vector @@ q.tsq
      AND ($3 = '' OR nc.tags @> ARRAY[$3])
      AND ($4 = '' OR nc.file_path LIKE $4 || '%')
    LIMIT 20
)
SELECT nc.file_path, nc.heading_path, left(nc.content, 1500) AS snippet,
       nc.tags, nc.outgoing_links,
       COALESCE(1.0 / (60 + v.rn), 0) + COALESCE(1.0 / (60 + f.rn), 0) AS score
FROM vec v
FULL JOIN fts f USING (id)
JOIN note_chunks nc ON nc.id = COALESCE(v.id, f.id)
ORDER BY score DESC
LIMIT $5
```
Parameters: `$1 = query_vec` (list of 768 floats), `$2 = query_text`, `$3 = tag`, `$4 = folder`, `$5 = clamp_limit(limit)`.

**Why it is shaped this way — do not simplify:**
* Two candidate CTEs, each capped at **20**, before the `LIMIT` on the fusion. Fusing the full table defeats the point of the rank cap.
* **`FULL JOIN` + `COALESCE(v.id, f.id)`** is the load-bearing part: a chunk that matched only the vector ranking still appears (and vice versa) with `1.0/(60+rank)` contributed by the non-null side alone. `data.rank_fused.rsv`-style inner joins silently drop good candidates.
* `k = 60` is the documented RRF constant. Keep it a literal in SQL or a named constant in Python — do not make it configurable (`AGENTS.md` warns against configuration for fixed values).
* `left(nc.content, 1500)` enforces the per-chunk truncation from `docs/DATABASE.md` §4 in the DB, so a huge section cannot blow the 16 KB tool-output cap (`NFR-01`).
* Filters are applied to **both** CTEs. If you filter only `fts`, a vector-only hit in an excluded folder leaks through.
* `websearch_to_tsquery` (not `to_tsquery`) because it tolerates user-typed `&&`, `|` and other tsquery syntax without raising.
* **Empty `$2`** yields an empty tsquery → the `fts` CTE returns nothing; the vector side still works. That is correct, not a bug. A stopword-only Russian query behaves the same way.

### 4. Row mapping
`SearchHit(file_path, heading_path, score=float(row["score"]), snippet=str(row["snippet"]), tags=list(row["tags"]), outgoing_links=list(row["outgoing_links"]))`. Guard against `None` for the array columns (`or []`) so an empty result row never raises.

### 5. Return contract
Return `[]` when nothing matches. Order is `score DESC`, ties broken by Postgres — do not add a secondary sort key unless a test demands it.

## Unit / Integration Tests to Write
`tests/mcp/test_008_hybrid_search.py` (DB-gated; seed rows with known embeddings, e.g. chunk A `[0.1]*768`, chunk B with a dissimilar vector and matching Russian text):

1. `test_clamp_limit_below_and_above` — `clamp_limit(0) == 1`, `clamp_limit(99) == 10`, `clamp_limit(5) == 5`.
2. `test_returns_hits_for_matching_chunk` — a query whose text appears in a chunk returns that chunk, with `score > 0`.
3. `test_vector_only_match_is_not_dropped` — a chunk that ranks only via cosine similarity still appears (exercises the `FULL JOIN`).
4. `test_full_text_only_match_is_not_dropped` — a chunk with no vector similarity but exact text match still appears.
5. `test_rrf_score_formula` — assert the returned score equals `1/(60+vec_rank) + 1/(60+fts_rank)` for a dual-matched chunk, and is `< 1/60` for a single-side match.
6. `test_dual_match_ranks_above_single_match` — a chunk matching both signals outranks one matching only one.
7. `test_ranking_is_descending` — scores in the returned list are sorted.
8. `test_tag_filter_excludes_other_tags` — seed two chunks with different tags, filter by one, assert the other is absent.
9. `test_folder_prefix_filter` — `folder="Projects/"` returns only `Projects/*` rows (assert no `Other/` path).
10. `test_folder_filter_without_trailing_slash_matches_prefix` — `"Projects"` should still behave as a prefix, not an equality.
11. `test_limit_is_respected_and_clamped` — seed 12 matching chunks; `limit=2` → 2 rows; `limit=99` → 10 rows.
12. `test_snippet_truncated_to_1500` — a 5000-char chunk yields `len(snippet) <= 1500`.
13. `test_empty_query_text_returns_vector_hits` — `query_text=""` does not raise and still returns vector matches.
14. `test_no_match_returns_empty_list` — unrelated query returns `[]`.
15. `test_russian_full_text_matches` — a Russian query matches the Russian `B` weight; `test_english_full_text_matches` the English `C` weight.
16. `test_tags_and_links_are_returned` — `SearchHit.tags` / `outgoing_links` round-trip from the DB.
17. `test_garbage_query_does_not_raise` — a query full of tsquery metacharacters (`&&`, `|`, `!`) does not error (`websearch_to_tsquery` safety).

## Definition of Done (Verification Commands)
```bash
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_008_hybrid_search.py -v
uv run pytest -m "not eval"
```
`repository.py` total line count must remain ≤ 300; if not, move the read-side helpers into `src/notekeeper_mcp/storage/queries.py` and re-import (the cap is an `AGENTS.md` hard constraint, overriding `ARCHITECTURE.md`'s file list).

## Result

**Status:** DONE — `hybrid_search()` + `clamp_limit()` appended to
`src/notekeeper_mcp/storage/repository.py` (214 lines, under the 300 cap, so no `queries.py` split was
needed), `tests/mcp/test_008_hybrid_search.py` (19 tests: 1 pure + 18 DB-gated).

**Gate (all green, live `pgvector/pgvector:pg17` on `127.0.0.1:5432`):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 34 files already formatted
uv run mypy src tests                                Success: no issues found in 27 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
NK_TEST_DB_DSN=... uv run pytest tests/mcp/test_008_hybrid_search.py -v   19 passed
uv run pytest -m "not eval"                          115 passed, 35 skipped   (no NK_TEST_DB_DSN)
NK_TEST_DB_DSN=... uv run pytest -m "not eval"       150 passed
```

**Decisions / deviations worth knowing:**
* The SQL is the guide's query verbatim, including `FULL JOIN` + `COALESCE(v.id, f.id)` and both
  filters in both CTEs. Mutation-checked: replacing `FULL JOIN` with `JOIN` fails 7 tests, and removing
  the `folder` filter from the `vec` CTE fails exactly the two folder tests; the file was then restored
  byte-identically and re-ran green.
* `test_no_match_returns_empty_list` asserts `[]` on an **empty index only**. The `vec` CTE has no
  distance threshold, so with any rows seeded every query returns at least the top-20 nearest chunks
  (floor `1/(60+20)`). That is the documented behaviour of the query, not a defect introduced here — a
  similarity cutoff would be a product decision, not a silent addition to the verbatim SQL.
* Added one test beyond the 17 listed: `test_vector_hit_outside_tag_filter_does_not_leak` seeds the
  closest chunk with the *excluded* tag, so it only passes when the `vec` CTE filters too (the listed
  `test_tag_filter_excludes_other_tags` cannot catch a missing vector-side filter).
* Ranking assertions pin exact RRF values (`2/61` for a dual match, `1/62` for a vector-only rank 2),
  which is also how the `russian`/`english` weights are proved: a Russian or English full-text match
  shows up as `2/61`, unattainable if the `fts_vector` dictionary had not matched.
* The module is not wholly DB-gated: a `pool` fixture calls `pytest.skip` instead of a module-level
  `pytestmark`, so the pure `clamp_limit` test still runs in the default gate.
* Filter parameters are typed by Postgres itself (`$3 = ''`, `$4 || '%'`) — asyncpg resolves both to
  `text` without explicit casts, so the validated query needed no edits.
