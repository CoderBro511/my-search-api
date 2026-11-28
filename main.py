import os
import re
from typing import List, Optional
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from cachetools import TTLCache
import psycopg2
from psycopg2.extras import execute_values

app = FastAPI()

DATABASE_URL = os.environ.get("DATABASE_URL")
API_KEY = os.environ.get("API_KEY")

# Render ki RAM me 5,000 popular searches 10 minute tak save rahenge (Neon CU bachane ke liye)
search_cache = TTLCache(maxsize=5000, ttl=600)


def get_conn():
    return psycopg2.connect(DATABASE_URL)


def verify_api_key(x_api_key: Optional[str]):
    if not API_KEY or x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API Key")


def clean_words(text: str) -> List[str]:
    # English, numbers aur Hindi words safe tarike se nikalta hai (zero SQL syntax error)
    return re.findall(r"[a-zA-Z0-9\u0900-\u097F]+", text.lower())[:8]


class TitleItem(BaseModel):
    id: Optional[int] = None
    title: str = Field(..., min_length=1, max_length=300)
    popularity: int = Field(default=1, ge=0)


class BulkUpload(BaseModel):
    items: List[TitleItem] = Field(..., min_length=1, max_length=2000)


@app.get("/")
def home():
    # Ye endpoint DB ko touch nahi karta, isse Neon sota rahega
    return {"status": "Live"}


@app.post("/upload")
def upload_title(item: TitleItem, x_api_key: Optional[str] = Header(default=None)):
    verify_api_key(x_api_key)
    clean_title = item.title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")

    conn = get_conn()
    cur = conn.cursor()
    try:
        if item.id is not None:
            cur.execute(
                """
                INSERT INTO posts (id, title, popularity)
                VALUES (%s, %s, %s)
                ON CONFLICT (id) DO UPDATE
                SET title = EXCLUDED.title, popularity = EXCLUDED.popularity
                RETURNING id;
                """,
                (item.id, clean_title, item.popularity),
            )
        else:
            cur.execute(
                """
                INSERT INTO posts (title, popularity)
                VALUES (%s, %s)
                RETURNING id;
                """,
                (clean_title, item.popularity),
            )
        saved_id = cur.fetchone()[0]
        conn.commit()
        return {"id": saved_id}
    finally:
        cur.close()
        conn.close()


@app.post("/upload-bulk")
def upload_bulk(payload: BulkUpload, x_api_key: Optional[str] = Header(default=None)):
    verify_api_key(x_api_key)
    with_id = [(x.id, x.title.strip(), x.popularity) for x in payload.items if x.id is not None and x.title.strip()]
    without_id = [(x.title.strip(), x.popularity) for x in payload.items if x.id is None and x.title.strip()]

    saved_ids = []
    conn = get_conn()
    cur = conn.cursor()
    try:
        if with_id:
            rows = execute_values(
                cur,
                """
                INSERT INTO posts (id, title, popularity)
                VALUES %s
                ON CONFLICT (id) DO UPDATE
                SET title = EXCLUDED.title, popularity = EXCLUDED.popularity
                RETURNING id;
                """,
                with_id,
                fetch=True,
            )
            saved_ids.extend(r[0] for r in rows)

        if without_id:
            rows = execute_values(
                cur,
                """
                INSERT INTO posts (title, popularity)
                VALUES %s
                RETURNING id;
                """,
                without_id,
                fetch=True,
            )
            saved_ids.extend(r[0] for r in rows)

        conn.commit()
        return {"count": len(saved_ids), "ids": saved_ids}
    finally:
        cur.close()
        conn.close()


@app.get("/search")
def search_ids(
    q: str = Query(..., min_length=2),
    limit: int = Query(default=5, ge=1, le=50),
):
    words = clean_words(q)
    # 1 akshar ki query par DB wake nahi hoga
    if not words or (len(words) == 1 and len(words[0]) < 2):
        return {"ids": []}

    cache_key = f"{' '.join(words)}|{limit}"
    if cache_key in search_cache:
        return {"ids": search_cache[cache_key]}

    exact_pattern = f"%{q.strip()}%"
    and_tsquery = " & ".join(f"{w}:*" for w in words)

    conn = get_conn()
    cur = conn.cursor()
    try:
        # Koi heavy query 3 second se zyada CPU na khaye
        cur.execute("SET LOCAL statement_timeout = '3000';")

        # Stage 1: High-accuracy AND match (saare words + prefix match)
        cur.execute(
            """
            SELECT id
            FROM posts
            WHERE tsv @@ to_tsquery('simple', %s)
            ORDER BY (
                ts_rank(tsv, to_tsquery('simple', %s)) * 10.0 +
                CASE WHEN title ILIKE %s THEN 5.0 ELSE 0.0 END +
                (LN(popularity + 1) * 0.3)
            ) DESC
            LIMIT %s;
            """,
            (and_tsquery, and_tsquery, exact_pattern, limit),
        )
        ids = [row[0] for row in cur.fetchall()]

        # Stage 2: Agar results kam mile aur query me 1 se zyada words hain, to OR fallback
        if len(ids) < limit and len(words) > 1:
            remaining = limit - len(ids)
            or_tsquery = " | ".join(f"{w}:*" for w in words)

            if ids:
                cur.execute(
                    """
                    SELECT id
                    FROM posts
                    WHERE tsv @@ to_tsquery('simple', %s)
                      AND NOT (id = ANY(%s))
                    ORDER BY (
                        ts_rank(tsv, to_tsquery('simple', %s)) * 10.0 +
                        (LN(popularity + 1) * 0.3)
                    ) DESC
                    LIMIT %s;
                    """,
                    (or_tsquery, ids, or_tsquery, remaining),
                )
            else:
                cur.execute(
                    """
                    SELECT id
                    FROM posts
                    WHERE tsv @@ to_tsquery('simple', %s)
                    ORDER BY (
                        ts_rank(tsv, to_tsquery('simple', %s)) * 10.0 +
                        (LN(popularity + 1) * 0.3)
                    ) DESC
                    LIMIT %s;
                    """,
                    (or_tsquery, or_tsquery, remaining),
                )
            ids.extend(row[0] for row in cur.fetchall())

        search_cache[cache_key] = ids
        return {"ids": ids}
    finally:
        cur.close()
        conn.close()
