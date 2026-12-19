from contextlib import asynccontextmanager
from pathlib import Path
import json
import logging
import os
from time import perf_counter
from uuid import UUID

import requests
import tokenize

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from typing import Annotated, Literal

from conversation_store import ConversationStore
from housing_eligibility import POLICY_NAME, housing_application, housing_eligibility, housing_followup
from policy_store import load_active_policies

BASE_DIR = Path(__file__).resolve().parent
SEARCH_MODULE_PATH = BASE_DIR / "search_engine.py"
RAG_MODULE_PATH = BASE_DIR / "rag.py"
CSV_PATH = BASE_DIR / "daejeon_youth_policy_detail_all.csv"
HTML_PATH = BASE_DIR / "daejeon-youth-policy-compass-fastapi.html"
NO_RAG_HTML_PATH = BASE_DIR / "daejeon-youth-policy-compass-no-rag.html"

OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct-q4_K_M")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "180"))
OLLAMA_PLAN_TIMEOUT = int(os.getenv("OLLAMA_PLAN_TIMEOUT_SECONDS", "120"))
if min(OLLAMA_TIMEOUT, OLLAMA_PLAN_TIMEOUT) <= 0:
    raise ValueError("Ollama 응답 대기 시간은 양의 정수(초)로 설정해주세요.")
RESULT_LIMIT = 3
MIN_SCORE = 0.25
logger = logging.getLogger("uvicorn.error")

def validate_python_file(path):
    with tokenize.open(str(path)) as source_file:
        source = source_file.read()

    if source.lstrip().startswith("{"):
        try:
            content = json.loads(source)
        except json.JSONDecodeError:
            content = None

        if isinstance(content, dict) and "cells" in content and "nbformat" in content:
            raise RuntimeError(
                f"{path.name}의 내용은 아직 Jupyter 노트북 JSON입니다. "
                "원본 .ipynb를 Python 파일로 내보내거나 코드 셀을 "
                "복사해서 저장하세요. 확장자 변경만으로는 변환되지 않습니다."
            )

    try:
        compile(source, str(path), "exec")
    except SyntaxError as exc:
        raise RuntimeError(
            f"{path.name}:{exc.lineno} Python 문법 오류: {exc.msg}. "
            "노트북 전용 %, ! 명령이나 변환 과정의 들여쓰기를 확인하세요."
        ) from exc

@asynccontextmanager
async def lifespan(application):
    required_files = (SEARCH_MODULE_PATH, RAG_MODULE_PATH, HTML_PATH, NO_RAG_HTML_PATH)
    missing_files = [str(path) for path in required_files if not path.is_file()]
    if missing_files:
        raise FileNotFoundError(
            "필수 파일을 찾을 수 없습니다. 아래 위치를 확인하세요:\n"
            + "\n".join(missing_files)
        )

    validate_python_file(SEARCH_MODULE_PATH)
    validate_python_file(RAG_MODULE_PATH)

    store = ConversationStore()
    store.initialize()
    policies = load_active_policies(store.path, CSV_PATH)

    from search_engine import PolicySearchEngine
    from rag import OllamaRAG

    print("검색 엔진 초기화 중...")
    engine = PolicySearchEngine(policies=policies)
    if not callable(getattr(engine, "search", None)):
        raise TypeError("PolicySearchEngine 클래스에 search()가 필요합니다.")

    rag = OllamaRAG(
        model_name=OLLAMA_MODEL, base_url=OLLAMA_BASE_URL,
        timeout=OLLAMA_TIMEOUT, plan_timeout=OLLAMA_PLAN_TIMEOUT,
    )
    if not callable(getattr(rag, "generate_answer", None)):
        raise TypeError(
            "OllamaRAG 클래스에 generate_answer()가 필요합니다. "
            "summarize_policy()뿐 아니라 전체 클래스를 rag.py로 옮기세요."
        )

    application.state.engine = engine
    application.state.rag = rag
    application.state.conversation_store = store
    print("검색 엔진, Ollama RAG 및 상담 기록 DB 초기화 완료")

    try:
        yield
    finally:
        application.state.engine = None
        application.state.rag = None
        application.state.conversation_store = None

app = FastAPI(
    title="대전 청년정책 RAG API",
    version="1.0.0",
    lifespan=lifespan,
)

# 같은 주소에서 화면과 API를 제공하는 VM에서는 빈 값으로 CORS를 끕니다.
cors_origins = [
    origin.strip() for origin in os.getenv("POLICY_CORS_ORIGINS", "*").split(",")
    if origin.strip()
]
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

class SearchRequest(BaseModel):
    query: str

class ConversationMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=16000)
    policies: list[str] = Field(default_factory=list, max_length=3)

class FeedbackReference(BaseModel):
    record_id: UUID
    token: str = Field(min_length=32, max_length=128)

class ChatRequest(BaseModel):
    query: str = Field(max_length=2000)
    history: list[ConversationMessage] = Field(default_factory=list)
    # 0_ 대화 ID는 기록을 묶는 데만 사용
    conversation_id: UUID | None = None
    feedback: FeedbackReference | None = None

class FeedbackRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128)
    helpful: bool = Field(strict=True)
    reason: Literal["mismatch", "explanation", "outdated"] | None = None
    policy_index: int | None = Field(default=None, ge=0, le=2, strict=True)
    policy_indices: list[Annotated[int, Field(ge=0, le=2, strict=True)]] | None = Field(default=None, min_length=1, max_length=3)
    details: str = Field(default="", max_length=1000)

@app.get("/")
def home():
    return {"message": "대전 청년정책 RAG API 서버 정상 작동 중"}

@app.get("/web")
def web():
    return FileResponse(HTML_PATH, media_type="text/html")

@app.get("/web-no-rag")
def web_no_rag():
    return FileResponse(NO_RAG_HTML_PATH, media_type="text/html")

def is_invalid_query(query):
    q = query.strip().lower()

    if q in {
        "hi", "hello", "hey", "안녕", "안녕하세요", "ㅎㅇ", "하이",
        "뭐해", "뭐하냐", "뭐함", "ㅋㅋ", "ㅎㅎ", "test", "테스트",
    }:
        return True

    policy_keywords = (
        "청년", "정책", "지원", "지원금", "대전", "취업", "취준", "구직", "일자리", "인턴", "면접",
        "주거", "월세", "전세", "보증금", "자취", "독립", "창업", "사업", "예비창업",
        "교육", "자격증", "어학", "토익", "직무", "문화", "공연", "전시", "결혼", "신혼",
    )
    if any(word in q for word in policy_keywords):
        return False

    off_topic_keywords = (
        "여행", "맛집", "음식", "저녁", "점심", "아침", "먹을까", "먹고", "날씨",
        "게임", "영화", "드라마", "노래", "음악", "축구", "야구", "농구",
        "주식", "코인", "비트코인", "로또", "연애", "데이트",
    )
    return len(q) < 3 or any(word in q for word in off_topic_keywords)

def serialize_policies(policies):
    """검색과 상담에서 동일한 정책 카드 형식을 사용합니다."""
    score_fields = (
        "dense_score", "keyword_score", "hybrid_score", "condition_score", "final_score",
    )
    return [
        {
            "rank": rank,
            "policy_name": item["policy_name"],
            "url": item["url"],
            **{key: float(item[key]) for key in score_fields},
            "reasons": item["reasons"],
        }
        for rank, item in enumerate(policies[:RESULT_LIMIT], start=1)
    ]

def run_search(query):
    """검색 결과를 두 API에서 공유하는 웹 응답 형식으로 변환합니다."""
    search_results = app.state.engine.search(query, top_k=RESULT_LIMIT)
    policies = search_results["results"]
    if not policies:
        raise HTTPException(
            status_code=404,
            detail="관련 정책을 찾지 못했습니다. 나이, 거주지역, 취업상태, 관심 분야 등을 포함해서 다시 입력해주세요.",
        )
    if float(policies[0]["final_score"]) < MIN_SCORE:
        raise HTTPException(
            status_code=404,
            detail="질문과 관련성이 높은 대전 청년정책을 찾지 못했습니다. 검색 조건을 구체적으로 입력해주세요.",
        )
    return search_results, serialize_policies(policies)

def handle_search(request, *, use_rag):
    """입력 검증, 검색, 오류 처리 및 시간을 공통 관리합니다."""
    query = request.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="질문을 입력해주세요.")
    if is_invalid_query(query):
        raise HTTPException(
            status_code=400,
            detail=(
                "대전 청년정책과 관련된 질문을 입력해주세요. "
                "예: '대전에 사는 24살 취업 준비생인데 받을 수 있는 지원이 있어?'"
            ),
        )
    started = perf_counter()
    search_seconds = 0.0
    try:
        search_results, results = run_search(query)
        search_seconds = perf_counter() - started
        answer = (
            app.state.rag.generate_answer(query, search_results, top_k=RESULT_LIMIT)
            if use_rag else ""
        )
        return {
            "query": query,
            "conditions": search_results["conditions"],
            "results": results,
            "answer": answer,
        }
    except HTTPException:
        raise
    except requests.Timeout as exc:
        raise HTTPException(status_code=504, detail="AI 답변 생성 시간이 초과되었습니다. 잠시 후 다시 검색해주세요.") from exc
    except requests.ConnectionError as exc:
        raise HTTPException(status_code=503, detail="AI 서버에 연결할 수 없습니다. Ollama 실행 상태를 확인해주세요.") from exc
    except requests.HTTPError as exc:
        logger.exception("Ollama request failed")
        raise HTTPException(status_code=502, detail="AI 서버가 요청을 처리하지 못했습니다.") from exc
    except Exception as exc:
        logger.exception("Policy search failed (rag=%s)", use_rag)
        raise HTTPException(status_code=500, detail="정책 검색 중 서버 오류가 발생했습니다. 서버 로그를 확인해주세요.") from exc
    finally:
        total_seconds = perf_counter() - started
        logger.info(
            "Policy request: rag=%s search=%.2fs answer=%.2fs total=%.2fs",
            use_rag, search_seconds, total_seconds - search_seconds, total_seconds,
        )

@app.post("/search")
def search_policy(request: SearchRequest):
    return handle_search(request, use_rag=True)

@app.post("/search-no-rag")
def search_policy_no_rag(request: SearchRequest):
    return handle_search(request, use_rag=False)

@app.post("/chat")
def chat(request: ChatRequest):
    """현재 대화와 검토된 일반 상담 사례를 참고하고 결과를 영구 보관합니다."""
    query = request.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="메시지를 입력해주세요.")
    history = [message.model_dump(exclude_defaults=True) for message in request.history]
    original_history = history
    # 1_ 요약에서 빠질 수 있는 이전 추천 목록을 먼저 보관
    recommended_names = []
    for message in history:
        if message["role"] != "assistant":
            continue
        names = message.get("policies", [])
        if not names and "\n참고 정책(순서대로): " in message["content"]:
            names = message["content"].rsplit("\n참고 정책(순서대로): ", 1)[1].split(" / ")
        for name in names:
            name = name.strip()
            if name and name not in recommended_names:
                recommended_names.append(name)
    started = perf_counter()
    store = getattr(app.state, "conversation_store", None)
    record = None
    cases = []
    feedback_source = None
    feedback_context = None
    excluded_policies = []
    conversation_id = str(request.conversation_id) if request.conversation_id else None
    if request.feedback is not None:
        if store is None:
            raise HTTPException(status_code=503, detail="평가 기록을 확인할 수 없어요. 잠시 후 다시 시도해주세요.")
        try:
            feedback_source = store.get_authorized_exchange(
                str(request.feedback.record_id), request.feedback.token,
            )
        except Exception as exc:
            logger.exception("Counselor feedback lookup failed")
            raise HTTPException(status_code=503, detail="평가 기록을 확인하지 못했어요. 잠시 후 다시 시도해주세요.") from exc
        if feedback_source is None:
            raise HTTPException(status_code=404, detail="다시 안내할 답변을 확인할 수 없어요.")
        if feedback_source["helpful"] is not False or feedback_source["feedback_reason"] not in ("mismatch", "explanation"):
            raise HTTPException(status_code=409, detail="평가 내용이 변경됐어요. 아쉬운 이유를 다시 선택해주세요.")
        if conversation_id is not None and conversation_id != feedback_source["conversation_id"]:
            raise HTTPException(status_code=409, detail="해당 답변의 대화에서 다시 시도해주세요.")
        conversation_id = feedback_source["conversation_id"]
        target_indices = feedback_source["feedback_policy_indices"]
        targets = feedback_source["policies"]
        if target_indices is not None:
            targets = [targets[index] for index in target_indices]
        excluded_policies = list(feedback_source.get("excluded_policies", []))
        if feedback_source["feedback_reason"] == "mismatch":
            for policy in targets:
                target = {"policy_name": policy["policy_name"], "url": policy.get("url", "")}
                if target not in excluded_policies:
                    excluded_policies.append(target)
        feedback_context = {
            "reason": feedback_source["feedback_reason"],
            "details": feedback_source["feedback_details"],
            "previous_question": feedback_source["query"],
            "previous_reply": feedback_source["reply"],
            "target_policies": [policy["policy_name"] for policy in targets],
        }
    if store is not None:
        try:
            record = store.start_exchange(query, conversation_id)
        except Exception:
            # 2_ 기록 저장에 실패해도 상담은 계속 진행
            logger.exception("Counselor record creation failed")

    def finish(payload, search_query=""):
        memory = {"saved": False, "referenced_cases": len(cases)}
        if record is not None:
            memory["conversation_id"] = record["conversation_id"]
            try:
                store.complete_exchange(
                    record["record_id"], reply=payload["reply"], answer=payload["answer"],
                    search_query=search_query, policies=payload["results"],
                    memory_ids=[case["id"] for case in cases],
                    excluded_policies=excluded_policies,
                )
                memory.update(record, saved=True)
            except Exception:
                logger.exception("Counselor record completion failed")
        return {**payload, "memory": memory}

    def record_failure(status_code):
        if record is not None:
            try:
                store.fail_exchange(record["record_id"], status_code)
            except Exception:
                logger.exception("Counselor failure record update failed")

    try:
        history = app.state.rag.prepare_conversation_history(history)
        if feedback_context is not None and feedback_context["reason"] == "explanation":
            plan = {"action": "search", "search_query": feedback_source["search_query"]}
        elif feedback_context is None and housing_followup(original_history, query):
            plan = {
                "action": "search", "search_query": f"{POLICY_NAME} 신청 자격",
                "search_mode": "detail", "target_policies": [POLICY_NAME],
            }
        else:
            planning_query = query
            if feedback_context is not None:
                planning_query = (
                    "이전 상담에서 찾던 내용: " + (feedback_source["search_query"] or feedback_source["query"])
                    + "\n앞서 추천한 정책이 맞지 않아 다른 정책을 찾아주세요."
                )
                if feedback_context["details"]:
                    planning_query += "\n사용자가 추가하거나 정정한 조건(이전 조건보다 우선): " + feedback_context["details"]
            plan = app.state.rag.plan_conversation(planning_query, history)
        if plan["action"] == "reply":
            return finish({
                "query": query, "reply": plan["reply"].strip(),
                "conditions": {}, "results": [], "answer": "",
            })
        search_query = plan["search_query"].strip()
        search_mode = plan.get("search_mode", "recommend")
        if search_mode == "alternatives":
            for name in recommended_names:
                target = {"policy_name": name}
                if target not in excluded_policies:
                    excluded_policies.append(target)
        search_options = {"excluded_policies": excluded_policies} if excluded_policies else {}
        if search_mode == "detail" and plan.get("target_policies"):
            search_options["target_policy_names"] = plan["target_policies"]
        search_results = (
            app.state.engine.search(search_query, top_k=RESULT_LIMIT, **search_options)
            if search_query else {"conditions": {}, "results": []}
        )
        if search_mode != "recommend":
            search_results = {**search_results, "search_mode": search_mode}
        if plan.get("user_situation"):
            search_results = {**search_results, "user_situation": plan["user_situation"]}
        if store is not None and search_results["results"]:
            try:
                cases = store.search_cases(search_query, limit=3)
            except Exception:
                logger.exception("Counselor case lookup failed")
        extra = {"counseling_cases": cases} if cases else {}
        if feedback_context is not None:
            extra["feedback_context"] = feedback_context
        policies = search_results["results"]
        results = serialize_policies(policies)
        question = None
        for card, policy in zip(results, policies):
            eligibility = housing_eligibility(policy, original_history, query)
            if eligibility is not None:
                card["eligibility"] = eligibility
                card["application"] = housing_application(policy)
                question = eligibility["next_question"]
                break
        if question:
            search_results = {**search_results, "has_eligibility_followup": True}
        reply, answer = app.state.rag.generate_conversation_answer(
            query, history, search_results, top_k=RESULT_LIMIT, **extra,
        )
        if question:
            reply = f"{reply}\n\n{POLICY_NAME} 조건을 이어서 확인할게요. {question}"
        return finish({
            "query": query, "reply": reply,
            "conditions": search_results["conditions"],
            "results": results,
            "answer": answer,
        }, search_query)
    except requests.Timeout as exc:
        record_failure(504)
        raise HTTPException(status_code=504, detail="상담 답변에 시간이 걸리고 있어요. 잠시 후 다시 보내주세요.") from exc
    except requests.ConnectionError as exc:
        record_failure(503)
        raise HTTPException(status_code=503, detail="AI 상담 서버에 연결할 수 없습니다. 잠시 후 다시 보내주세요.") from exc
    except (requests.HTTPError, RuntimeError) as exc:
        record_failure(502)
        logger.exception("Counselor model response failed")
        raise HTTPException(status_code=502, detail="상담 답변을 처리하지 못했습니다. 다시 보내주세요.") from exc
    except Exception as exc:
        record_failure(500)
        logger.exception("Counselor request failed")
        raise HTTPException(status_code=500, detail="상담 중 오류가 발생했습니다. 잠시 후 다시 보내주세요.") from exc
    finally:
        logger.info("Counselor request: total=%.2fs history_messages=%d", perf_counter() - started, len(history))

@app.post("/feedback/{record_id}")
def leave_feedback(record_id: UUID, request: FeedbackRequest):
    """해당 답변을 받은 브라우저의 답변별 토큰으로만 평가를 갱신합니다."""
    store = getattr(app.state, "conversation_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="지금은 평가를 저장할 수 없어요. 잠시 후 다시 시도해주세요.")
    try:
        saved = store.set_feedback(
            str(record_id), request.token, request.helpful,
            reason=request.reason, policy_index=request.policy_index,
            policy_indices=request.policy_indices, details=request.details,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Counselor feedback persistence failed")
        raise HTTPException(status_code=503, detail="평가를 저장하지 못했어요. 잠시 후 다시 시도해주세요.") from exc
    if not saved:
        raise HTTPException(status_code=404, detail="평가할 답변을 확인할 수 없어요.")
    actions = {
        "mismatch": ("retry_recommendations", "알려주신 조건을 바탕으로 정책을 다시 찾아볼게요."),
        "explanation": ("explain", "어려웠던 내용을 더 쉽게 다시 설명해드릴게요."),
        "outdated": ("review_requested", "알려주신 내용을 확인할 대상으로 남겼어요. 확인 결과에 따라 안내를 개선할게요."),
    }
    action, message = actions.get(request.reason, (None, "평가를 남겼어요. 답변 개선에 참고할게요."))
    return {"saved": True, "helpful": request.helpful, "next_action": action, "message": message}

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=18001)
