import numpy as np

from app.embeddings import embed
from app.store import DATA, conn


def split_text(text: str, max_chars: int = 500) -> list[str]:
    """Режем текст на куски по абзацам, чтобы не рвать мысль посередине."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks, current = [], ""
    for p in paragraphs:
        if current and len(current) + len(p) > max_chars:
            chunks.append(current)
            current = ""
        current = (current + "\n\n" + p).strip()
    if current:
        chunks.append(current)
    return chunks


def index_notes():
    """Режем заметки с собесов на куски и кладём в базу вместе с векторами."""
    conn.execute("TRUNCATE chunks")
    items = []  # (файл, кусок)
    for path in sorted((DATA / "notes").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title = text.splitlines()[0]  # первая строка — заголовок: компания и должность
        for part in split_text(text):
            if not part.startswith(title):
                part = title + "\n\n" + part  # каждому куску — заголовок, чтобы было понятно, о какой компании речь
            items.append((path.name, part))

    vectors = embed([part for _, part in items])
    for (source, part), vector in zip(items, vectors):
        conn.execute(
            "INSERT INTO chunks (source, content, embedding) VALUES (%s, %s, %s)",
            (source, part, np.array(vector)),
        )
    return len(items)


def search_notes(query: str, limit: int = 4) -> list[dict]:
    """Гибридный поиск: по смыслу (векторы) + по словам (полнотекстовый поиск Postgres).
    Два списка склеиваем: чем выше кусок в любом из них, тем больше у него очков."""
    query_vector = np.array(embed([query])[0])

    by_meaning = conn.execute(
        "SELECT id FROM chunks ORDER BY embedding <=> %s LIMIT 10",
        (query_vector,),
    ).fetchall()
    by_words = conn.execute(
        """SELECT id FROM chunks
           WHERE tsv @@ websearch_to_tsquery('russian', %s)
           ORDER BY ts_rank(tsv, websearch_to_tsquery('russian', %s)) DESC
           LIMIT 10""",
        (query, query),
    ).fetchall()

    scores = {}
    for ranking in (by_meaning, by_words):
        for place, row in enumerate(ranking):
            scores[row["id"]] = scores.get(row["id"], 0) + 1 / (60 + place)

    best = sorted(scores, key=scores.get, reverse=True)[:limit]
    rows = conn.execute("SELECT id, source, content FROM chunks WHERE id = ANY(%s)", (best,)).fetchall()
    rows.sort(key=lambda r: best.index(r["id"]))
    # score — сумма очков из двух списков. Один список даёт максимум 1/60 ≈ 0.0167,
    # значит всё, что больше, нашлось и по смыслу, и по словам.
    # score ставим первым ключом, чтобы он попал в плашку (она обрезана до 300 символов)
    return [{"score": round(scores[r["id"]], 4), "source": r["source"], "content": r["content"]} for r in rows]
