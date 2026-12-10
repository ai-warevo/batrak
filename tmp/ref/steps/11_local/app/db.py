import os

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:secret@localhost:5434/postgres")

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    id          INT PRIMARY KEY,
    title       TEXT NOT NULL,
    company     TEXT NOT NULL,
    city        TEXT NOT NULL,
    format      TEXT NOT NULL,
    salary_from INT,
    salary_to   INT,
    currency    TEXT NOT NULL,
    experience  TEXT NOT NULL,
    text        TEXT NOT NULL,
    embedding   vector(1024)
);

CREATE TABLE IF NOT EXISTS chunks (
    id        SERIAL PRIMARY KEY,
    source    TEXT NOT NULL,
    content   TEXT NOT NULL,
    embedding vector(1024) NOT NULL,
    tsv       tsvector GENERATED ALWAYS AS (to_tsvector('russian', content)) STORED
);

CREATE TABLE IF NOT EXISTS traces (
    id            SERIAL PRIMARY KEY,
    request_id    TEXT NOT NULL,
    step          INT NOT NULL,
    model         TEXT NOT NULL,
    input_tokens  INT NOT NULL,
    cache_read    INT NOT NULL DEFAULT 0,
    output_tokens INT NOT NULL,
    cost_usd      NUMERIC(10, 6) NOT NULL,
    tool_calls    TEXT NOT NULL,
    duration_ms   INT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- если таблица traces осталась с прошлого блока без этой колонки
ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_read INT NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS applications (
    id         SERIAL PRIMARY KEY,
    company    TEXT NOT NULL,
    position   TEXT NOT NULL,
    vacancy_id INT,
    status     TEXT NOT NULL DEFAULT 'sent',
    note       TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def connect():
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    register_vector(conn)
    return conn


def create_tables(conn):
    conn.execute(SCHEMA)
