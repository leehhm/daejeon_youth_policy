import os
import re
import numpy as np
import pandas as pd
import faiss

from sentence_transformers import SentenceTransformer
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

QUERY_EXPANSION_ENABLED = os.getenv("POLICY_QUERY_EXPANSION", "0").strip().lower() in {"1", "true", "yes", "on"}

class PolicySearchEngine:
    FIELD_KEYWORDS = {
        "취업": ["취업", "취준", "구직", "일자리", "인턴", "면접", "채용", "직무", "일경험"],
        "주거": ["주거", "월세", "전세", "보증금", "임차", "자취", "독립", "주택", "임대"],
        "창업": ["창업", "예비창업", "사업 시작", "사업자", "사업화", "스타트업", "창업공간", "창업교육", "창업자금"],
        "교육": ["교육", "자격증", "어학", "토익", "시험", "직무교육", "훈련", "응시료", "자기계발"],
        "문화": ["문화", "공연", "전시", "예술"],
        "네트워킹": ["모임", "네트워킹", "커뮤니티", "교류", "청년공간", "청년센터"],
        "결혼": ["결혼", "신혼", "신혼부부", "혼인", "부부"],
    }

    def __init__(
        self,
        csv_path=None,
        embedding_model="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        *,
        policies=None,
    ):
        if (csv_path is None) == (policies is None):
            raise ValueError("CSV 경로 또는 정책 목록 중 하나를 지정해주세요.")
        self.csv_path = csv_path

        self.df = pd.DataFrame.from_records(policies) if policies is not None else pd.read_csv(csv_path)

        if "status" in self.df.columns:
            total_count = len(self.df)
            self.df = self.df[self.df["status"] == "active"].reset_index(drop=True)
            print(f"전체 정책 이력: {total_count}개")
            print(f"검색 대상 활성 정책: {len(self.df)}개")

        self.df["clean_text"] = self.df["full_text"].fillna("").apply(self.clean_text)

        # 0_ 검색마다 DataFrame을 조회하지 않도록 미리 변환
        self.policy_records = self.df[["policy_name", "detail_url", "clean_text"]].copy()
        self.policy_records["policy_name"] = self.policy_records["policy_name"].astype(str)
        self.policy_records = self.policy_records.to_dict("records")
        self.model = SentenceTransformer(embedding_model)

        self.documents = self.build_documents()
        self.build_dense_index()
        self.build_tfidf_index()

    def clean_text(self, text):
        remove_patterns = (
            "대전청년포털", "본문 바로가기", "주메뉴 바로가기", "메뉴 바로가기",
            "로그인", "회원가입", "사이트맵", "개인정보처리방침", "이메일무단수집거부", "저작권정책",
        )
        lines = (line.strip() for line in str(text).split("\n"))
        text = "\n".join(line for line in lines if line and not any(pattern in line for pattern in remove_patterns))
        text = re.sub(r"[ \t]+", " ", text)
        return text.strip()

    def build_documents(self):
        # 1_ 정책명 표현을 강조하려고 제목을 세 번 사용
        documents = []
        for _, row in self.df.iterrows():
            title = f"정책명: {row['policy_name']}\n"
            documents.append("\n" + title * 3 + f"\n정책 상세내용:\n{row['clean_text']}\n")
        return documents

    def build_dense_index(self):
        # 2_ L2 정규화한 벡터의 내적으로 코사인 유사도 계산
        embeddings = self.model.encode(self.documents, convert_to_numpy=True, show_progress_bar=True)
        faiss.normalize_L2(embeddings)
        self.dense_index = faiss.IndexFlatIP(embeddings.shape[1])
        self.dense_index.add(embeddings)

    def build_tfidf_index(self):
        self.tfidf_vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=1)
        self.tfidf_matrix = self.tfidf_vectorizer.fit_transform(self.documents)

    def extract_user_conditions(self, query):
        conditions = {
            "age": None,
            "region": None,
            "employment": None,
            "student": None,
            "field": None
        }

        age_match = re.search(r"(\d{2})\s*살", query)
        if age_match:
            conditions["age"] = int(age_match.group(1))

        if "대전" in query:
            conditions["region"] = "대전"

        if any(word in query for word in ["취준", "취업 준비", "취업준비", "구직", "미취업"]):
            conditions["employment"] = "미취업"
        elif any(word in query for word in ["재직", "직장인", "회사 다니"]):
            conditions["employment"] = "재직"

        if any(word in query for word in ["대학생", "재학생", "학교 다니"]):
            conditions["student"] = True

        if any(word in query for word in ["과학기술", "이공계", "공학", "연구", "R&D"]):
            conditions["field"] = "과학기술"
        return conditions

    def expand_query(self, query):
        rules = (
            (
                ("취업 준비생", "취업준비생", "취업 준비", "취업준비", "취준", "오래됐", "오랫동안",
                 "장기 미취업", "장기미취업", "자신감", "의욕", "막막", "뭘 해야", "무엇을 해야",
                 "구직 포기", "구직단념"),
                "청년도전 지원사업 장기미취업 구직단념 구직의욕 자신감회복 취업준비 맞춤형프로그램 취업역량 구직지원",
            ),
            (
                ("취업", "취준", "취업 준비", "취업준비", "구직", "일자리", "면접", "인턴", "직무", "일 경험", "일경험"),
                "취업 구직 일자리 인턴 면접 취업지원 취업준비 구직청년 일경험 직무경험 취업역량",
            ),
            (
                ("월세", "집", "주거", "전세", "주택", "보증금", "독립", "자취", "임차", "이사"),
                "주거 월세 전세 임차보증금 주택 청년주거 자취 독립 주택임차보증금 주거비 주택지원 전세자금 월세지원",
            ),
            (("결혼", "신혼", "부부", "신혼부부"), "결혼 신혼부부 결혼장려금 신혼부부지원 청년부부"),
            (
                ("창업", "사업자", "사업 시작", "창업 준비", "창업준비", "가게", "스타트업", "예비창업"),
                "창업 예비창업 청년창업 창업지원 창업교육 창업공간 스타트업 사업화 창업자금 초기자금",
            ),
            (
                ("자격증", "시험", "교육", "공부", "어학", "토익", "훈련"),
                "자격증 응시료 교육지원 어학시험 청년교육 시험지원 취업역량 직무교육 자기계발",
            ),
        )
        words = [query]
        for keywords, related in rules:
            if any(keyword in query for keyword in keywords):
                words.append(related)
        if any(word in query for word in ("모임", "네트워킹", "커뮤니티", "교류", "사람 만나", "친구 만들", "친구", "사람")):
            words.append("청년공간 네트워킹 청년커뮤니티 청년모임 교류프로그램 청년활동 청년센터")
        elif any(word in query for word in ("문화", "공연", "전시", "예술", "축제")):
            words.append("청년문화 공연 전시 예술 문화활동 문화지원")
        return " ".join(words)

    def calculate_condition_score(self, user_conditions, policy_text):
        score = 0
        reasons = []
        text = str(policy_text)

        if user_conditions["region"] == "대전" and "대전" in text:
            score += 1
            reasons.append("대전 지역 조건 관련")

        age = user_conditions["age"]
        if age is not None:
            for start, end in re.findall(r"(\d{2})\s*[~\-–]\s*(\d{2})\s*세", text):
                start, end = int(start), int(end)
                if start <= age <= end:
                    score += 2
                    reasons.append(f"연령 조건 충족 가능 ({start}~{end}세)")
                    break
            else:
                reasons.append("연령 조건 확인 필요")

        employment = user_conditions["employment"]
        if employment == "미취업" and any(word in text for word in ("미취업", "구직", "구직청년", "취업지원", "구직단념")):
            score += 2
            reasons.append("미취업/구직 상태와 관련")
        elif employment == "재직" and any(word in text for word in ("재직", "근로자", "직장인")):
            score += 2
            reasons.append("재직 상태와 관련")
        if user_conditions["student"] is True and any(word in text for word in ("대학생", "재학생", "대학교")):
            score += 1
            reasons.append("대학생 대상과 관련")
        field = user_conditions["field"]
        if field in (None, "과학기술") and any(
            word in text for word in ("과학기술인", "이공계", "과학기술 분야", "연구개발")
        ):
            if field is None:
                score -= 1
                reasons.append("전문분야 조건 확인 필요")
            else:
                score += 2
                reasons.append("과학기술 분야와 관련")
        return score, reasons

    def calculate_field_match_score(self, query, policy_name, policy_text, query_fields=None):
        policy_name = str(policy_name).lower()
        policy_text = str(policy_text).lower()
        if query_fields is None:
            query_fields = self._query_fields(query)
        if not query_fields:
            return 0.0, []
        score = 0.0
        matched_fields = []
        requested_title_match = False
        for field in query_fields:
            keywords = self.FIELD_KEYWORDS[field]
            if any(keyword in policy_name for keyword in keywords):
                score += 2.0
                matched_fields.append(f"{field}(정책명)")
                requested_title_match = True
            elif sum(keyword in policy_text for keyword in keywords) >= 2:
                score += 0.5
                matched_fields.append(field)
        if not requested_title_match:
            for field, keywords in self.FIELD_KEYWORDS.items():
                if field not in query_fields and any(keyword in policy_name for keyword in keywords):
                    score -= 1.2
                    break
        return score, matched_fields

    def _query_fields(self, query):
        query = str(query).lower()
        return [
            field for field, keywords in self.FIELD_KEYWORDS.items()
            if any(keyword in query for keyword in keywords)
        ]

    def search(
        self, query, top_k=5, candidate_k=20, dense_weight=0.55,
        keyword_weight=0.45, condition_weight=0.08, field_weight=0.18,
        excluded_policies=None, target_policy_names=None, *, query_expansion=None,
    ):
        user_conditions = self.extract_user_conditions(query)
        if query_expansion is None:
            query_expansion = QUERY_EXPANSION_ENABLED
        search_text = self.expand_query(query) if query_expansion else query
        query_embedding = self.model.encode([search_text], convert_to_numpy=True)
        faiss.normalize_L2(query_embedding)
        dense_scores, dense_indices = self.dense_index.search(query_embedding, len(self.df))
        scores = np.zeros(len(self.df), dtype=np.float64)
        indices = dense_indices[0]
        valid = indices >= 0
        scores[indices[valid]] = dense_scores[0, valid]
        query_tfidf = self.tfidf_vectorizer.transform([search_text])
        keyword_scores = cosine_similarity(query_tfidf, self.tfidf_matrix)[0]
        hybrid_scores = scores * dense_weight + keyword_scores * keyword_weight
        # 3_ 후보 수를 제한하기 전에 제외 정책을 걸러냄
        excluded_urls, excluded_names = set(), set()
        for policy in excluded_policies or []:
            if not isinstance(policy, dict):
                continue
            url = policy.get("url")
            name = policy.get("policy_name")
            if isinstance(url, str) and url.strip():
                excluded_urls.add(url.strip())
            elif isinstance(name, str) and name.strip():
                excluded_names.add(name.strip())
        if target_policy_names:
            # 4_ 상세 질문은 기존 순위와 관계없이 지정한 정책을 조회
            candidates = [
                index for name in dict.fromkeys(target_policy_names) for index, row in enumerate(self.policy_records)
                if row["policy_name"] == name and name not in excluded_names
                and str(row.get("detail_url", "")).strip() not in excluded_urls
            ]
        else:
            candidates = np.argsort(-hybrid_scores, kind="stable")
            if excluded_urls or excluded_names:
                candidates = [
                    index for index in candidates
                    if str(self.policy_records[index].get("detail_url", "")).strip() not in excluded_urls
                    and str(self.policy_records[index]["policy_name"]).strip() not in excluded_names
                ]
            candidates = candidates[:candidate_k]
        query_fields = self._query_fields(query)
        challenge_intent = any(word in query for word in (
            "취업 준비생", "취업준비생", "취업 준비", "취업준비", "취준",
            "오래됐", "오랫동안", "자신감", "의욕", "막막", "뭘 해야", "구직단념",
        ))
        reranked = []
        for index in candidates:
            idx = int(index)
            row = self.policy_records[idx]
            condition_score, reasons = self.calculate_condition_score(user_conditions, row["clean_text"])
            field_score, matched_fields = self.calculate_field_match_score(
                query, row["policy_name"], row["clean_text"], query_fields=query_fields,
            )
            if matched_fields:
                reasons.append("관심 분야 일치: " + ", ".join(matched_fields))
            challenge_bonus = 0.0
            if challenge_intent and "청년도전" in row["policy_name"]:
                challenge_bonus = 0.20
                reasons.append("취업 장기화/구직의욕 회복 질문과 직접 관련")
            final_score = (
                float(hybrid_scores[idx]) + condition_score * condition_weight
                + field_score * field_weight + challenge_bonus
            )
            reranked.append({
                "index": idx,
                "policy_name": row["policy_name"],
                "url": row["detail_url"],
                "clean_text": row["clean_text"],
                "dense_score": float(scores[idx]),
                "keyword_score": float(keyword_scores[idx]),
                "hybrid_score": float(hybrid_scores[idx]),
                "condition_score": condition_score,
                "field_match_score": field_score,
                "matched_fields": matched_fields,
                "final_score": final_score,
                "reasons": reasons,
            })
        if not target_policy_names:
            reranked.sort(key=lambda item: item["final_score"], reverse=True)
            reranked = [item for item in reranked if item["final_score"] >= 0.30]
            if any(item["field_match_score"] > 0 for item in reranked):
                reranked = [item for item in reranked if item["field_match_score"] > 0]
        return {"query": query, "conditions": user_conditions, "results": reranked[:top_k]}
