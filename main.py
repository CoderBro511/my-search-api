import os
from fastapi import FastAPI
import psycopg2
from psycopg2.extras import RealDictCursor

app = FastAPI()

# यह लिंक हम सीधे Render की सेटिंग्स से उठाएंगे ताकि पासवर्ड सुरक्षित रहे
DATABASE_URL = os.environ.get("DATABASE_URL")

@app.get("/")
def home():
    return {"status": "Search Engine is Live!"}

@app.get("/search")
def search_best_match(q: str, limit: int = 5):
    if not q or not q.strip():
        return {"query": q, "best_matches": []}
        
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    cur = conn.cursor()
    
    sql = """
        SELECT 
            id, 
            content,
            (
                ts_rank_cd(tsv, plainto_tsquery('simple', %s)) * 10.0 +
                CASE WHEN content ILIKE %s THEN 5.0 ELSE 0.0 END +
                (LN(popularity + 1) * 0.3)
            ) AS final_score
        FROM posts
        WHERE tsv @@ plainto_tsquery('simple', %s)
        ORDER BY final_score DESC
        LIMIT %s;
    """
    
    exact_pattern = f"%{q.strip()}%"
    cur.execute(sql, (q, exact_pattern, q, limit))
    best_matches = cur.fetchall()
    
    cur.close()
    conn.close()
    
    return {"query": q, "best_matches": best_matches}
