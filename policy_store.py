"""전체 정책 CSV를 네이버 클라우드 MySQL 또는 로컬 SQLite에 동기화합니다."""

from contextlib import closing
import csv
import logging
import os
from pathlib import Path
import sqlite3
import ssl


logger = logging.getLogger("uvicorn.error")
_FIELDS = ("detail_url", "policy_name", "full_text", "status", "last_updated", "source")


def _read_snapshot(path):
    rows = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        headers = reader.fieldnames or []
        if not set(_FIELDS).issubset(headers) or len(set(headers)) != len(headers):
            raise ValueError("정책 CSV의 필수 열이 없거나 열 이름이 중복됩니다.")
        for position, row in enumerate(reader):
            if None in row or any(not (row[key] or "").strip() for key in _FIELDS):
                raise ValueError(f"정책 CSV {reader.line_num}행의 열 수 또는 필수 값이 잘못되었습니다.")
            url = row["detail_url"].strip()
            if url in rows:
                raise ValueError(f"정책 CSV {reader.line_num}행의 상세 URL이 중복됩니다.")
            if row["status"] not in ("active", "inactive"):
                raise ValueError(f"정책 CSV {reader.line_num}행의 상태가 잘못되었습니다.")
            rows[url] = {**row, "detail_url": url, "position": position}
    if not any(row["status"] == "active" for row in rows.values()):
        raise ValueError("정책 CSV에 검색 가능한 활성 정책이 없습니다.")
    return rows


_MYSQL_TABLE = """
    CREATE TABLE IF NOT EXISTS policies (
        detail_url VARCHAR(768) COLLATE utf8mb4_bin PRIMARY KEY,
        policy_name TEXT NOT NULL,
        full_text MEDIUMTEXT NOT NULL,
        status ENUM('active','inactive') NOT NULL,
        last_updated VARCHAR(64) NOT NULL,
        source VARCHAR(255) NOT NULL,
        `position` INT UNSIGNED NOT NULL
    ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4
"""

_SQLITE_TABLE = """
    CREATE TABLE IF NOT EXISTS policies (
        detail_url TEXT PRIMARY KEY NOT NULL,
        policy_name TEXT NOT NULL,
        full_text TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active', 'inactive')),
        last_updated TEXT NOT NULL,
        source TEXT NOT NULL,
        position INTEGER NOT NULL
    )
"""


def _connect_mysql():
    required = ("HOST", "DATABASE", "USER", "PASSWORD", "SSL_CA")
    missing = [f"POLICY_MYSQL_{name}" for name in required if not os.getenv(f"POLICY_MYSQL_{name}")]
    if missing:
        raise RuntimeError("정책 MySQL 연결 설정이 비어 있습니다. " + ", ".join(missing))
    port = int(os.getenv("POLICY_MYSQL_PORT", "3306"))
    if not 1 <= port <= 65535:
        raise ValueError("POLICY_MYSQL_PORT는 1~65535 사이의 정수여야 합니다.")

    import pymysql

    tls = ssl.create_default_context(cafile=os.environ["POLICY_MYSQL_SSL_CA"])
    return pymysql.connect(
        host=os.environ["POLICY_MYSQL_HOST"], port=port,
        database=os.environ["POLICY_MYSQL_DATABASE"], user=os.environ["POLICY_MYSQL_USER"],
        password=os.environ["POLICY_MYSQL_PASSWORD"], ssl=tls,
        charset="utf8mb4", autocommit=False, connect_timeout=10, read_timeout=30, write_timeout=30,
    )


def _sync(cursor, rows, mysql):
    # CSV는 전체 목록입니다. 빠진 공고는 이력을 보존하고 검색에서 제외합니다.
    cursor.execute("SELECT detail_url FROM policies WHERE status='active'" + (" FOR UPDATE" if mysql else ""))
    active_urls = {row[0] for row in cursor}
    placeholder = "%s" if mysql else "?"
    cursor.executemany(
        f"UPDATE policies SET status='inactive' WHERE detail_url={placeholder}",
        ((url,) for url in active_urls - rows.keys()),
    )
    if mysql:
        cursor.executemany("""
            INSERT INTO policies (detail_url, policy_name, full_text, status, last_updated, source, `position`)
            VALUES (%(detail_url)s, %(policy_name)s, %(full_text)s, %(status)s,
                    %(last_updated)s, %(source)s, %(position)s) AS incoming
            ON DUPLICATE KEY UPDATE
                policy_name=incoming.policy_name, full_text=incoming.full_text, status=incoming.status,
                last_updated=incoming.last_updated, source=incoming.source, `position`=incoming.`position`
        """, list(rows.values()))
        return
    cursor.executemany("""
        INSERT INTO policies (detail_url, policy_name, full_text, status, last_updated, source, position)
        VALUES (:detail_url, :policy_name, :full_text, :status, :last_updated, :source, :position)
        ON CONFLICT(detail_url) DO UPDATE SET
            policy_name=excluded.policy_name, full_text=excluded.full_text, status=excluded.status,
            last_updated=excluded.last_updated, source=excluded.source, position=excluded.position
    """, rows.values())


def load_active_policies(db_path, csv_path):
    """검증된 목록 전체를 한 번에 반영합니다. CSV 오류 시 직전 저장본을 사용합니다."""
    backend = os.environ.get("POLICY_DB_BACKEND", "sqlite").strip().lower()
    if backend not in ("sqlite", "mysql"):
        raise ValueError("POLICY_DB_BACKEND는 mysql 또는 sqlite로 지정해주세요.")
    mysql = backend == "mysql"
    try:
        rows = _read_snapshot(csv_path)
        if mysql and any(len(url) > 768 for url in rows):
            raise ValueError("MySQL에 저장할 정책 상세 URL은 768자 이하여야 합니다.")
    except (OSError, csv.Error, ValueError) as exc:
        rows = None
        logger.warning("정책 CSV를 반영하지 못해 기존 DB를 사용합니다. %s", exc)

    connection = _connect_mysql() if mysql else sqlite3.connect(db_path, timeout=10)
    with closing(connection) as db, closing(db.cursor()) as cursor:
        # MySQL DDL은 암묵적으로 커밋되므로 데이터 변경 전에 테이블을 준비합니다.
        cursor.execute(_MYSQL_TABLE if mysql else _SQLITE_TABLE)
        cursor.execute("START TRANSACTION" if mysql else "BEGIN IMMEDIATE")
        try:
            if rows is not None:
                _sync(cursor, rows, mysql)
            cursor.execute("""
                SELECT policy_name, detail_url, full_text
                FROM policies WHERE status='active' ORDER BY `position`
            """)
            active = [dict(policy_name=name, detail_url=url, full_text=text) for name, url, text in cursor]
            if not active:
                raise RuntimeError(f"DB에 활성 정책이 없습니다. 최초 실행에는 정상적인 정책 CSV가 필요합니다. {csv_path}")
            cursor.execute("SELECT count(*) FROM policies")
            total = cursor.fetchone()[0]
            db.commit()
        except Exception:
            db.rollback()
            raise

    logger.info("정책 DB(%s) 전체 %d건, 활성 %d건", backend, total, len(active))
    return active
