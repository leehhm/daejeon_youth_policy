"""Private chat storage and explicitly reviewed, reusable counseling examples.

Conversation IDs only group records. They are never access credentials. Raw chat
records have no public retrieval API; only the server-side review CLI reads them.
"""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import unicodedata
from uuid import UUID, uuid4

def default_db_path():
    return Path(os.getenv("POLICY_MEMORY_DB") or Path(__file__).resolve().parent / "data" / "conversations.sqlite3")

def _now():
    return datetime.now(timezone.utc).isoformat()

# 0_ 자동 탐지 후 검토자가 이름·상세 주소 등 식별 정보를 확인
_PERSONAL_DATA = re.compile(
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
    r"|(?:https?://|www\.)\S+"
    r"|(?<!\d)\d{6}[\s-]*[1-8]\d{6}(?!\d)"
    r"|(?<!\d)(?:\+?82[\s.-]?)?0?1[016789][\s.-]?\d{3,4}[\s.-]?\d{4}(?!\d)"
    r"|(?<!\d)0[2-6]\d?[\s.-]\d{3,4}[\s.-]\d{4}(?!\d)"
    r"|(?<!\d)(?:\d[\s-]?){10,}(?!\d)",
    re.IGNORECASE,
)

_TOPICS = {
    "housing": ("월세", "전세", "주거", "자취", "보증금", "임대료", "임대주택"),
    "jobs": ("취업", "취준", "구직", "일자리", "취직", "면접", "직장", "인턴"),
    "business": ("창업", "사업자", "사업화", "기업"),
    "education": ("교육", "장학", "학비", "등록금", "자격증", "학자금", "학습"),
    "culture": ("문화", "공연", "전시", "예술"),
    "health": ("건강", "심리", "마음", "우울", "치료"),
}
_NOISE = (
    "지원받", "지원금", "지원", "정책", "청년", "대전", "알려주세요", "알려줘",
    "있을까요", "있나요", "있어요", "받을", "어떻게", "가능", "신청", "방법",
    "안내", "관련", "추천", "질문", "알고싶", "궁금", "해주세요", "부탁",
)

def _topics(text):
    return {topic for topic, words in _TOPICS.items() if any(word in text for word in words)}

def _grams(text):
    text = unicodedata.normalize("NFKC", text).lower()
    for old, new in (("취준", "취업준비"), ("취직", "취업"), ("구직", "취업"),
                     ("일자리", "취업"), ("임대료", "월세")):
        text = text.replace(old, new)
    for noise in _NOISE:
        text = text.replace(noise, "")
    text = re.sub(r"[^a-z0-9가-힣]", "", text)
    return Counter(text[index:index + width] for width in (2, 3, 4)
                   for index in range(max(0, len(text) - width + 1)))

def _decode_feedback_indices(result):
    indices = result.pop("feedback_policy_indices_json")
    legacy_index = result["feedback_policy_index"]
    if indices is not None:
        return json.loads(indices)
    return [legacy_index] if legacy_index is not None else None

class ConversationStore:
    def __init__(self, path=None):
        self.path = Path(path if path is not None else default_db_path()).expanduser()

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        self.path.chmod(0o600)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3):
                raise RuntimeError("지원하지 않는 상담 DB 버전입니다.")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS exchanges (
                    record_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    reply TEXT NOT NULL DEFAULT '',
                    answer TEXT NOT NULL DEFAULT '',
                    search_query TEXT NOT NULL DEFAULT '',
                    policies_json TEXT NOT NULL DEFAULT '[]',
                    memory_ids_json TEXT NOT NULL DEFAULT '[]',
                    feedback_token_hash TEXT NOT NULL,
                    helpful INTEGER CHECK (helpful IN (0, 1)),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'completed', 'failed')),
                    error_status INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS exchanges_conversation
                    ON exchanges(conversation_id, created_at);
                CREATE INDEX IF NOT EXISTS exchanges_created ON exchanges(created_at);
                CREATE TABLE IF NOT EXISTS approved_cases (
                    id TEXT PRIMARY KEY,
                    source_record_id TEXT NOT NULL UNIQUE REFERENCES exchanges(record_id) ON DELETE CASCADE,
                    question TEXT NOT NULL,
                    guidance TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                    reviewed_at TEXT NOT NULL
                );
            """)
            # 1_ 동시 시작과 재시도를 위해 스키마 변경과 버전 갱신을 한 트랜잭션으로 처리
            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(exchanges)")}
            additions = {
                "feedback_reason": "TEXT CHECK (feedback_reason IN ('mismatch', 'explanation', 'outdated'))",
                "feedback_details": "TEXT NOT NULL DEFAULT ''",
                "feedback_policy_index": "INTEGER CHECK (feedback_policy_index >= 0)",
                "feedback_policy_indices_json": "TEXT",
                "excluded_policies_json": "TEXT NOT NULL DEFAULT '[]'",
            }
            for name, definition in additions.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE exchanges ADD COLUMN {name} {definition}")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS policy_reports (
                    id TEXT PRIMARY KEY,
                    source_record_id TEXT NOT NULL REFERENCES exchanges(record_id) ON DELETE CASCADE,
                    policy_key TEXT NOT NULL,
                    policy_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved')),
                    resolution TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source_record_id, policy_key)
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS policy_reports_status ON policy_reports(status, updated_at)")
            connection.execute("PRAGMA user_version = 3")

    def start_exchange(self, query, conversation_id=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("질문은 1~2000자로 입력해주세요.")
        conversation_id = str(UUID(str(conversation_id))) if conversation_id else str(uuid4())
        record_id = str(uuid4())
        token = secrets.token_urlsafe(32)
        timestamp = _now()
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO exchanges (record_id, conversation_id, query, feedback_token_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (record_id, conversation_id, query.strip(), hashlib.sha256(token.encode()).hexdigest(), timestamp, timestamp),
            )
        return {"record_id": record_id, "conversation_id": conversation_id, "feedback_token": token}

    def complete_exchange(self, record_id, *, reply, answer, search_query, policies, memory_ids, excluded_policies=None):
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE exchanges SET reply=?, answer=?, search_query=?, policies_json=?, memory_ids_json=?, excluded_policies_json=?, status='completed', error_status=NULL, updated_at=? WHERE record_id=? AND status='pending'",
                (reply, answer, search_query, json.dumps(policies, ensure_ascii=False),
                 json.dumps(memory_ids, ensure_ascii=False), json.dumps(excluded_policies or [], ensure_ascii=False), _now(), record_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("완료할 대기 중 상담 기록을 찾지 못했습니다.")

    def fail_exchange(self, record_id, status_code):
        with self._connection() as connection:
            connection.execute(
                "UPDATE exchanges SET status='failed', error_status=?, updated_at=? WHERE record_id=? AND status='pending'",
                (int(status_code), _now(), record_id),
            )

    @staticmethod
    def _authorized(row, token):
        if not isinstance(token, str):
            return False
        supplied_hash = hashlib.sha256(token.encode()).hexdigest()
        stored_hash = row["feedback_token_hash"] if row else "0" * 64
        valid = hmac.compare_digest(supplied_hash, stored_hash)
        return bool(valid and row and row["status"] == "completed")

    def get_authorized_exchange(self, record_id, token):
        """Private follow-up access, restricted to the original answer's token."""
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM exchanges WHERE record_id=?", (record_id,)).fetchone()
        return self._decode(row) if self._authorized(row, token) else None

    def set_feedback(self, record_id, token, helpful, *, reason=None, policy_index=None, policy_indices=None, details=""):
        if not isinstance(token, str) or not isinstance(helpful, bool):
            return False
        with self._connection() as connection:
            # 2_ 평가 변경·사례 철회·검토 요청을 함께 커밋
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT feedback_token_hash, status, policies_json FROM exchanges WHERE record_id=?", (record_id,),
            ).fetchone()
            if not self._authorized(row, token):
                return False
            if reason not in (None, "mismatch", "explanation", "outdated"):
                raise ValueError("올바르지 않은 평가 이유입니다.")
            if not isinstance(details, str) or len(details) > 1000:
                raise ValueError("평가 설명은 1000자 이내로 입력해주세요.")
            details = details.strip()
            if helpful and (reason is not None or policy_index is not None or policy_indices is not None or details):
                raise ValueError("긍정 평가에는 아쉬운 이유나 대상 정책을 함께 지정할 수 없습니다.")
            if reason is None and (policy_index is not None or policy_indices is not None or details):
                raise ValueError("평가 설명이나 대상 정책을 남기려면 이유를 선택해주세요.")
            policies = json.loads(row["policies_json"])
            if policy_index is not None and policy_indices is not None:
                raise ValueError("대상 정책은 한 가지 형식으로 지정해주세요.")
            if policy_indices is not None:
                if (
                    reason != "mismatch" or not isinstance(policy_indices, list)
                    or not 1 <= len(policy_indices) <= 3
                    or any(isinstance(index, bool) or not isinstance(index, int)
                           or index < 0 or index >= len(policies) for index in policy_indices)
                    or len(set(policy_indices)) != len(policy_indices)
                ):
                    raise ValueError("이 답변에 포함된 정책을 중복 없이 선택해주세요.")
                policy_indices = sorted(policy_indices)
                policy_index = policy_indices[0] if len(policy_indices) == 1 else None
            if policy_index is not None and (
                isinstance(policy_index, bool) or not isinstance(policy_index, int)
                or policy_index < 0 or policy_index >= len(policies)
            ):
                raise ValueError("이 답변에 포함된 정책을 선택해주세요.")
            timestamp = _now()
            connection.execute(
                "UPDATE exchanges SET helpful=?, feedback_reason=?, feedback_details=?, feedback_policy_index=?, feedback_policy_indices_json=?, updated_at=? WHERE record_id=?",
                (int(helpful), reason, details, policy_index,
                 json.dumps(policy_indices) if policy_indices is not None else None, timestamp, record_id),
            )
            if not helpful:
                # 3_ 긍정 평가로 바뀌어도 철회한 사례는 재승인 필요
                connection.execute("UPDATE approved_cases SET active=0 WHERE source_record_id=?", (record_id,))
            if reason == "outdated":
                selected = policies if policy_index is None else [policies[policy_index]]
                if not selected:
                    # 4_ 추천 정책이 없는 답변도 검토 대상에 포함
                    selected = [{"policy_name": "상담 답변 (정책 미지정)", "url": ""}]
                for policy in selected:
                    name = str(policy.get("policy_name", ""))
                    url = str(policy.get("url", ""))
                    policy_key = hashlib.sha256(json.dumps([url, name], ensure_ascii=False).encode()).hexdigest()
                    # 5_ 반복 신고는 메모만 갱신하고 검토 상태는 유지
                    connection.execute(
                        "INSERT INTO policy_reports (id, source_record_id, policy_key, policy_name, url, details, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_record_id, policy_key) "
                        "DO UPDATE SET details=excluded.details, updated_at=excluded.updated_at",
                        (str(uuid4()), record_id, policy_key, name, url, details, timestamp, timestamp),
                    )
        return True

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        result.pop("feedback_token_hash", None)
        for field in ("policies", "memory_ids", "excluded_policies"):
            result[field] = json.loads(result.pop(f"{field}_json"))
        result["feedback_policy_indices"] = _decode_feedback_indices(result)
        if result["helpful"] is not None:
            result["helpful"] = bool(result["helpful"])
        return result

    def get_exchange(self, record_id):
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM exchanges WHERE record_id=?", (record_id,)).fetchone()
        return self._decode(row)

    def list_exchanges(self, limit=20, status=None, offset=0):
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        if status not in (None, "pending", "completed", "failed"):
            raise ValueError("올바르지 않은 상담 상태입니다.")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT record_id, conversation_id, substr(query,1,200) AS query, status, helpful, "
                "feedback_reason, feedback_details, feedback_policy_index, feedback_policy_indices_json, created_at, updated_at FROM exchanges "
                + ("WHERE status=? " if status else "")
                + "ORDER BY created_at DESC, record_id LIMIT ? OFFSET ?",
                ((status,) if status else ()) + (limit, offset),
            ).fetchall()
        results = [dict(row) for row in rows]
        for result in results:
            result["feedback_policy_indices"] = _decode_feedback_indices(result)
        return results

    def list_policy_reports(self, status="pending", limit=20):
        """Operator-only queue; a report does not assert that a policy is wrong."""
        if status not in (None, "all", "pending", "resolved"):
            raise ValueError("올바르지 않은 정책 검토 상태입니다.")
        limit = max(1, min(int(limit), 200))
        filtered = status in ("pending", "resolved")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, source_record_id, policy_name, url, details, status, resolution, created_at, updated_at "
                "FROM policy_reports " + ("WHERE status=? " if filtered else "")
                + "ORDER BY updated_at DESC, id LIMIT ?",
                (status, limit) if filtered else (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def resolve_policy_report(self, report_id, resolution):
        if not isinstance(resolution, str) or not resolution.strip() or len(resolution) > 2000:
            raise ValueError("검토 결과를 1~2000자로 입력해주세요.")
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE policy_reports SET status='resolved', resolution=?, updated_at=? WHERE id=?",
                (resolution.strip(), _now(), report_id),
            )
        return cursor.rowcount == 1

    def approve_case(self, record_id, question, guidance):
        for value, name, maximum in ((question, "일반화한 질문", 1000), (guidance, "검토한 안내", 1500)):
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ValueError(f"{name}은 1~{maximum}자로 입력해주세요.")
            if _PERSONAL_DATA.search(value):
                raise ValueError("공유 사례에서 연락처·식별번호·URL 등 개인 식별 가능 정보를 제거해주세요.")
        with self._connection() as connection:
            source = connection.execute("SELECT status, helpful FROM exchanges WHERE record_id=?", (record_id,)).fetchone()
            if not source or source["status"] != "completed":
                raise ValueError("완료된 상담 기록만 검토할 수 있습니다.")
            if source["helpful"] == 0:
                raise ValueError("도움이 되지 않았다고 평가된 상담은 공유 사례로 승인할 수 없습니다.")
            existing = connection.execute("SELECT id FROM approved_cases WHERE source_record_id=?", (record_id,)).fetchone()
            case_id = existing["id"] if existing else str(uuid4())
            connection.execute(
                "INSERT INTO approved_cases (id, source_record_id, question, guidance, active, reviewed_at) VALUES (?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(source_record_id) DO UPDATE SET question=excluded.question, guidance=excluded.guidance, active=1, reviewed_at=excluded.reviewed_at",
                (case_id, record_id, question.strip(), guidance.strip(), _now()),
            )
        return case_id

    def revoke_case(self, case_id):
        with self._connection() as connection:
            cursor = connection.execute("UPDATE approved_cases SET active=0 WHERE id=?", (case_id,))
        return cursor.rowcount == 1

    def search_cases(self, query, limit=3):
        """Rank reviewed questions; never index or return source conversation text."""
        if not isinstance(query, str) or not query.strip():
            return []
        query = query[:2000]
        query_grams = _grams(query)
        if not query_grams:
            return []
        limit = max(0, min(int(limit), 3))
        if limit == 0:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT c.id, c.question, c.guidance FROM approved_cases c JOIN exchanges e ON e.record_id=c.source_record_id "
                "WHERE c.active=1 AND e.status='completed' AND (e.helpful IS NULL OR e.helpful=1) ORDER BY c.reviewed_at DESC, c.id",
            ).fetchall()
        documents = [(dict(row), _grams(row["question"])) for row in rows]
        if not documents:
            return []
        frequencies = Counter(gram for _, grams in documents for gram in grams)
        count = len(documents)

        def vector(grams):
            return {gram: (1 + math.log(frequency)) * (1 + math.log((count + 1) / (frequencies[gram] + 1)))
                    for gram, frequency in grams.items()}

        query_vector = vector(query_grams)
        query_norm = math.sqrt(sum(weight * weight for weight in query_vector.values()))
        query_topics = _topics(query)
        ranked = []
        for record, grams in documents:
            document_topics = _topics(record["question"])
            if query_topics and document_topics and not query_topics.intersection(document_topics):
                continue
            document_vector = vector(grams)
            document_norm = math.sqrt(sum(weight * weight for weight in document_vector.values()))
            if not document_norm:
                continue
            dot = sum(weight * document_vector.get(gram, 0) for gram, weight in query_vector.items())
            score = dot / (query_norm * document_norm)
            if score >= 0.24:
                ranked.append((score, record))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [record for _, record in ranked[:limit]]

    def stats(self):
        with self._connection() as connection:
            statuses = {row["status"]: row["count"] for row in connection.execute("SELECT status, count(*) AS count FROM exchanges GROUP BY status")}
            active = connection.execute(
                "SELECT count(*) FROM approved_cases c JOIN exchanges e ON e.record_id=c.source_record_id "
                "WHERE c.active=1 AND e.status='completed' AND (e.helpful IS NULL OR e.helpful=1)",
            ).fetchone()[0]
            cases = connection.execute("SELECT count(*) FROM approved_cases").fetchone()[0]
            reasons = {row["feedback_reason"]: row["count"] for row in connection.execute(
                "SELECT feedback_reason, count(*) AS count FROM exchanges "
                "WHERE helpful=0 AND feedback_reason IS NOT NULL GROUP BY feedback_reason",
            )}
            pending_reports = connection.execute("SELECT count(*) FROM policy_reports WHERE status='pending'").fetchone()[0]
        return {
            "exchanges": sum(statuses.values()), "statuses": statuses, "approved_cases": cases,
            "active_cases": active, "feedback_reasons": reasons, "pending_policy_reports": pending_reports,
        }
