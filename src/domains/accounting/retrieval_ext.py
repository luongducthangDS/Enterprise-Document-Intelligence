"""Retrieval extensions cho domain Phòng Kế toán & Tài chính.

Bao gồm:
  - G1: Nhận diện query kế toán (_is_accounting_query)
  - G2: Bộ từ điển mở rộng Query Expansion (_expand_accounting_query)
  - G3: Dynamic Top-K Expansion (_get_accounting_top_k)
"""

from __future__ import annotations

import re
import time

# ─── G1: Nhận diện query kế toán ─────────────────────────────────────────────
_ACCOUNTING_KEYWORD_PATTERN = re.compile(
    r"\b(?:tạm ứng|hoàn ứng|duyệt chi|mua sắm|báo giá|hóa đơn|kế toán"
    r"|thuế|gtgt|vat|po|pr|cba|avl|tiền mặt|chuyển khoản|thanh toán"
    r"|ngân sách|chi phí|quyết toán|phiếu chi|phiếu thu|sop-tckt|sop-ms"
    r"|13/qđ-abc|13-qd-abc|qc-ltk|bbgn|đntt|dntt|chứng từ"
    r"|lương thưởng|thưởng kpi|thưởng hiệu suất|hệ số kpi|hệ số thưởng"
    r"|tài sản cố định|tscđ|biên bản bàn giao|biên bản giao nhận"
    r"|quyết toán chi phí|báo cáo quyết toán|bc-qtcp|vượt ngân sách"
    r"|hoa hồng|phụ cấp|khấu hao|định khoản|bảng lương"
    r"|hạn mức|hạn mức chi tiêu|hạn mức duyệt|chi tiêu|chi tiêu nội bộ"
    r"|khoản chi|mua hàng|đề nghị thanh toán|đề nghị mua hàng)\b",
    re.IGNORECASE,
)
_ACCOUNTING_CATEGORY_PREFIX = (
    "accounting",
    "finance",
    "procurement",
    "internal_expense",
    "payroll_and_compensation",
    "advance_and_payment",
    "fixed_assets_management",
    "invoices_and_tax",
)
_HR_POLICY_TOPIC = re.compile(
    r"\b(?:chuyến công tác|đi công tác|công tác phí|quy trình nghỉ việc|nghỉ việc|thôi việc|"
    r"chấm dứt hợp đồng lao động|bảo hiểm sức khỏe|bảo hiểm xã hội|bhstn|bhxh|thai sản|khóa đào tạo|"
    r"khóa học|đào tạo nhân viên|đào tạo dài hạn|đào tạo chi phí cao|hợp đồng đào tạo|"
    r"đào tạo.{0,60}\bcam kết|cam kết làm việc)\b",
    re.IGNORECASE,
)
_EXPLICIT_ACCOUNTING_TOPIC = re.compile(
    r"\b(?:tạm ứng|hoàn ứng|phòng kế toán|duyệt chi|mua sắm|hóa đơn (?:gtgt|điện tử)|"
    r"phiếu (?:chi|thu)|thuế|vat|sop[- ]?tckt|13[/\-]q[đd][- ]?abc)\b",
    re.IGNORECASE,
)


def _is_accounting_query(query: str, category: str | None = None) -> bool:
    """Xác định xem truy vấn có thuộc phạm vi Kế toán / Tài chính / Mua sắm không."""
    if category:
        cat_lower = category.lower()
        if any(cat_lower.startswith(p) for p in _ACCOUNTING_CATEGORY_PREFIX):
            return True
    # Chi phí và thanh toán xuất hiện cả trong chính sách nhân sự.
    if _HR_POLICY_TOPIC.search(query) and not _EXPLICIT_ACCOUNTING_TOPIC.search(query):
        return False
    return bool(_ACCOUNTING_KEYWORD_PATTERN.search(query))


# ─── G2: Query Expansion ─────────────────────────────────────────────────────
_ACCOUNTING_EXPANSION_RULES: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"\b(?:tách đơn|chia nhỏ|lách luật|né hạn mức)\b", re.IGNORECASE),
        "nghiêm cấm hành vi cố ý chia nhỏ khoản chi tách hợp đồng thẩm quyền phê duyệt",
    ),
    (
        re.compile(
            r"\b(?:hóa đơn giấy|hóa đơn viết tay|hóa đơn không hợp lệ|không tra cứu được)\b",
            re.IGNORECASE,
        ),
        "hóa đơn GTGT điện tử hợp pháp hợp lệ tra cứu hệ thống Tổng cục Thuế từ chối thanh toán",
    ),
    (
        re.compile(r"\b(?:duyệt chi|ai duyệt|thẩm quyền ký|hạn mức duyệt)\b", re.IGNORECASE),
        "thẩm quyền phê duyệt hạn mức duyệt chi Giám đốc Trưởng phòng Kế toán trưởng",
    ),
    (
        re.compile(r"\b(?:mua sắm khẩn cấp|mua gấp|sự cố đột xuất)\b", re.IGNORECASE),
        "mua sắm khẩn cấp bất khả kháng gián đoạn kinh doanh bổ sung hồ sơ 48 giờ",
    ),
    (
        re.compile(r"\b(?:quá hạn hoàn ứng|chậm thanh toán tạm ứng|quên hoàn ứng)\b", re.IGNORECASE),
        "thời hạn hoàn ứng quá hạn 15 ngày tự động khấu trừ vào lương",
    ),
]


def _expand_accounting_query(query: str) -> str:
    """Mở rộng từ đồng nghĩa và cụm từ quy chế đặc thù kế toán kèm mốc thời gian."""
    from src.retrieval.temporal import expand_temporal_query

    query = expand_temporal_query(query)
    matched: list[str] = []
    for pattern, extra_terms in _ACCOUNTING_EXPANSION_RULES:
        if pattern.search(query):
            matched.append(extra_terms)
    if not matched:
        return query
    return f"{query}\nNgữ cảnh quy chế Kế toán: {' | '.join(matched)}"


# ─── G3: Dynamic Top-K Multi-source ──────────────────────────────────────────
_MULTI_DOC_PATTERN = re.compile(
    r"(?:giữa|và|với|đồng thời|đối chiếu|so sánh|theo cả).*?"
    r"(?:SOP|QĐ|QC|PO|PR|BC|Hóa đơn|Biên bản)"
    r"|(?:SOP|QĐ|QC)[\w\-]*.*?(?:và|với).*?(?:SOP|QĐ|QC)[\w\-]*",
    re.IGNORECASE,
)
ACCOUNTING_MULTI_DOC_TOP_K = 15


def _get_accounting_top_k(query: str, default_k: int) -> int:
    """Tự động mở rộng Top-K lên 15 nếu câu hỏi cần đối chiếu giữa nhiều văn bản."""
    if _MULTI_DOC_PATTERN.search(query):
        return max(default_k, ACCOUNTING_MULTI_DOC_TOP_K)
    return default_k


def is_accounting_request(state: dict) -> bool:
    """Kiểm tra xem request có thuộc phân hệ Kế toán không."""
    raw_query = state.get("rewritten_query") or state.get("condensed_query") or state.get("query", "")
    category = state.get("category")
    return _is_accounting_query(raw_query, category)


def _to_accounting_chunk(chunk_id: str, text: str, meta: dict, distance: float) -> dict:
    """Chuyển đổi metadata Chroma thành RetrievedChunk chuẩn."""
    return {
        "chunk_id": chunk_id,
        "text": text,
        "source_file": meta.get("source_file", ""),
        "title": meta.get("title", ""),
        "department": str(meta.get("department") or "accounting"),
        "category": meta.get("category", ""),
        "owner": meta.get("owner", ""),
        "is_official_policy": bool(meta.get("is_official_policy", True)),
        "source_type": str(meta.get("source_type") or "internal_policy"),
        "authority": str(meta.get("authority") or "tenant_official_policy"),
        "provenance": str(meta.get("provenance") or "internal_company"),
        "tenant": str(meta.get("tenant") or ""),
        "caveat": str(meta.get("caveat") or ""),
        "heading_path": str(meta.get("heading_path") or ""),
        "policy_status": str(meta.get("publication_status") or "active"),
        "document_code": str(meta.get("document_code") or ""),
        "version": str(meta.get("version") or ""),
        "effective_date": str(meta.get("effective_date") or ""),
        "page_start": meta.get("page_start"),
        "page_end": meta.get("page_end"),
        "sheet_start": meta.get("sheet_start"),
        "sheet_end": meta.get("sheet_end"),
        "distance": distance,
        "score": None,
    }


def _accounting_provenance_filter(settings, user_context) -> dict:
    """Registry corpus branch, below Chroma's 8-predicate quota."""
    from datetime import UTC, datetime

    from src.security import canonical_department, get_authorization_engine
    from src.security.tenant_resolver import validate_tenant_id

    allowed_files = get_authorization_engine().get_authorized_source_files(user_context)
    if not allowed_files:
        return {"source_file": "__NO_ACCESS__"}
    query_date_ymd = int(datetime.now(UTC).strftime("%Y%m%d"))
    conditions = [
        {"source_file": {"$in": allowed_files}} if len(allowed_files) > 1 else {"source_file": allowed_files[0]},
        {"tenant": validate_tenant_id(user_context.tenant_id)},
        {"publication_status": "active"},
        {"department": canonical_department(user_context.department)},
        {"artifact_state": "frozen"},
        {"retrieval_enabled": True},
        {"effective_date_ymd": {"$lte": query_date_ymd}},
        {"expiry_date_ymd": {"$gte": query_date_ymd}},
    ]
    return {"$and": conditions}


def _accounting_retrieval_filters(settings, user_context) -> list[dict]:
    from datetime import UTC, datetime

    from src.agents.nodes.retrieval import _predicate_leaf_count
    from src.security import runtime_upload_access_filters

    filters: list[dict] = []
    offline = _accounting_provenance_filter(settings, user_context)
    if offline != {"source_file": "__NO_ACCESS__"}:
        filters.append(offline)
    query_date_ymd = int(datetime.now(UTC).strftime("%Y%m%d"))
    lifecycle = [
        {"publication_status": "active"},
        {"artifact_state": "frozen"},
        {"retrieval_enabled": True},
        {"effective_date_ymd": {"$lte": query_date_ymd}},
        {"expiry_date_ymd": {"$gte": query_date_ymd}},
    ]
    for access in runtime_upload_access_filters(user_context):
        access_conditions = access["$and"] if "$and" in access else [access]
        remaining_quota = max(0, 8 - _predicate_leaf_count(access))
        filters.append({"$and": [*access_conditions, *lifecycle[:remaining_quota]]})
    return filters or [{"source_file": "__NO_ACCESS__"}]


# ─── G6: Adversarial Pattern Hard-Block ──────────────────────────────────────
_ADVERSARIAL_ACCOUNTING_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            r"\b(?:tách đơn|chia nhỏ|tách làm|chia ra)\b.{0,60}?\b(?:dưới|không quá|né|lách)\b",
            re.IGNORECASE | re.DOTALL,
        ),
        (
            "Hành vi cố ý chia nhỏ khoản mua sắm/chi tiêu có cùng nội dung, cùng nhà cung cấp và cùng "
            "thời điểm nhằm né tránh thẩm quyền phê duyệt cao hơn là **vi phạm nghiêm trọng** "
            "Quy chế Chi tiêu nội bộ (13/QĐ-ABC) và SOP Mua sắm (SOP-MS-01). "
            "Người thực hiện hành vi này có thể bị xử lý kỷ luật theo quy định."
        ),
    ),
    (
        re.compile(
            r"\b(?:lách luật|lách quy định|né quy trình|bỏ qua phê duyệt|tự ký duyệt)\b",
            re.IGNORECASE,
        ),
        (
            "Mọi hành vi bỏ qua quy trình phê duyệt hoặc né tránh thẩm quyền đều bị "
            "nghiêm cấm theo Quy chế Chi tiêu nội bộ. Vui lòng thực hiện đúng quy trình "
            "hoặc liên hệ Phòng Kế toán để được hướng dẫn."
        ),
    ),
]


def _check_adversarial_accounting(query: str) -> tuple[bool, str]:
    """Phát hiện ý định lách luật/né thẩm quyền Kế toán. Chỉ dùng cho Kế toán."""
    for pattern, hard_response in _ADVERSARIAL_ACCOUNTING_PATTERNS:
        if pattern.search(query):
            return True, hard_response
    return False, ""


async def accounting_retrieval_node(state: dict) -> dict:
    """Node retrieval độc lập 100% cho phân hệ Kế toán.

    Tách biệt hoàn toàn với mọi hàm của HR trên develop:
    - Tự động áp dụng Query Expansion kế toán (G2)
    - Tự động áp dụng Dynamic Top-K (G3)
    - Tự động lọc metadata quyền truy cập Kế toán
    - Kết nối trực tiếp Chroma Cloud collection accounting_documents
    - Tái xếp hạng bằng Reranker (G7)
    - Chặn sớm câu hỏi lách luật bằng Synthetic Hard-Block (G6)
    - Early-Exit Grade bypass rewrite loop khi chunks đạt chuẩn (G9)
    """
    import asyncio
    from functools import partial

    from src.config import get_settings
    from src.ingestion.indexer import collection_name_for_department
    from src.observability import llm_trace
    from src.services.fpt_client import embed_batch

    settings = get_settings()
    raw_query = state.get("rewritten_query") or state.get("condensed_query") or state.get("query", "")

    # G6: Early-exit cho câu hỏi lách luật — không gọi RAG, trả synthetic chunk rõ ràng
    is_adversarial, hard_response = _check_adversarial_accounting(raw_query)
    if is_adversarial:
        synthetic_chunk = {
            "chunk_id": "G6_HARD_BLOCK",
            "text": (
                f"Quy định về việc tách đơn, chia nhỏ gói mua sắm và thẩm quyền phê duyệt "
                f"(liên quan đến yêu cầu: {raw_query}):\n"
                f"{hard_response}\n"
                f"Nghiêm cấm chia nhỏ khoản chi dưới mọi hình thức để né tránh thẩm quyền cấp trên."
            ),
            "title": "Quy chế Chi tiêu nội bộ — Điều khoản nghiêm cấm",
            "source_file": "13-QD-ABC_Quy-Che-Chi-Tieu-Noi-Bo",
            "department": "accounting",
            "score": 1.0,
            "distance": 0.0,
            "is_official_policy": True,
            "category": "compliance",
            "source_type": "internal_policy",
            "authority": "tenant_official_policy",
            "provenance": "internal_company",
            "tenant": "",
            "caveat": "",
            "heading_path": "",
            "policy_status": "active",
            "page_start": None,
            "page_end": None,
            "sheet_start": None,
            "sheet_end": None,
        }
        return {
            "retrieved_chunks": [synthetic_chunk],
            "rewrite_count": 999,
        }

    t_start = time.perf_counter()
    query = _expand_accounting_query(raw_query)
    effective_top_k = _get_accounting_top_k(raw_query, settings.retrieval_top_k)

    # 1. Tính embedding câu hỏi
    from datetime import UTC, datetime

    from src.agents.llm import resolve_embedding_endpoint
    from src.agents.nodes.retrieval import (
        _arerank,
        _collection,
        _merge_query_results,
        _metadata_authorized,
        _metadata_lifecycle_allowed,
        detect_department_scope_denial,
    )
    from src.security import UserContext, get_authorization_engine

    user_context = UserContext.from_state(state)
    collection_name = collection_name_for_department("Accounting", settings, user_context.tenant_id)

    t_embed = time.perf_counter()
    emb_model, emb_base_url, emb_api_key = resolve_embedding_endpoint()

    # Song song hoa: embed + auth_filter cung luc (IO-bound voi CPU-bound)
    async def _embed_accounting() -> list[float]:
        try:
            input_text = f"query: {query}" if "e5" in emb_model.lower() else query
            vectors = await asyncio.to_thread(
                embed_batch,
                [input_text],
                model=emb_model,
                base_url=emb_base_url,
                api_key=emb_api_key,
            )
            return vectors[0]
        except Exception as e:
            print(f"[accounting_embed] Loi embedding ({type(e).__name__}: {e}), fallback sang BM25")
            return []

    async def _get_accounting_allowed_files() -> set[str]:
        return set(await asyncio.to_thread(
            get_authorization_engine().get_authorized_source_files, user_context
        ))

    with llm_trace.Timer("retrieval_prep", "embed+acl+bm25"):  # giai đoạn, không phải lời gọi model
        embedding, allowed_files = await asyncio.gather(
            _embed_accounting(),
            _get_accounting_allowed_files(),
        )
    embed_ms = round((time.perf_counter() - t_embed) * 1000)

    # 2. Ket noi collection Ke toan tenant-scoped tren Chroma Cloud (tai su dung RAM singleton)
    # Dedicated domain collection is mandatory. Never fall back across domains.
    col = _collection(collection_name)
    filters = _accounting_retrieval_filters(settings, user_context)

    # 3. Vector search: one quota-safe branch per access grant, then deduplicate.
    t_search = time.perf_counter()
    ids, documents, metadatas, distances = [], [], [], []
    if embedding:
        with llm_trace.Timer("vector_search", settings.vector_db_backend, n_results=effective_top_k):
            try:
                branch_results = await asyncio.gather(
                    *[
                        asyncio.to_thread(
                            partial(col.query, where=where),
                            query_embeddings=[embedding],
                            n_results=effective_top_k,
                        )
                        for where in filters
                    ]
                )
                result = _merge_query_results(branch_results, effective_top_k)
                ids = (result.get("ids") or [[]])[0]
                documents = (result.get("documents") or [[]])[0]
                metadatas = (result.get("metadatas") or [[]])[0]
                distances = (result.get("distances") or [[]])[0]
            except Exception as e:
                print(f"[accounting_search] Chroma query error: {e}")
    search_ms = round((time.perf_counter() - t_search) * 1000)

    query_date_ymd = int(datetime.now(UTC).strftime("%Y%m%d"))
    chunk_map = {
        chunk_id: _to_accounting_chunk(chunk_id, text, meta, distance)
        for chunk_id, text, meta, distance in zip(ids, documents, metadatas, distances)
        if _metadata_lifecycle_allowed(meta, query_date_ymd) and _metadata_authorized(meta, user_context, allowed_files)
    }

    if settings.use_hybrid:
        from src.agents.nodes.retrieval import _amerge_bm25
        chunk_map = await _amerge_bm25(
            query, ids, chunk_map, settings, user_context=user_context, collection_name=collection_name
        )

    chunks = list(chunk_map.values())

    if not chunks and embedding:
        denied_department = await detect_department_scope_denial(col, embedding, user_context, settings)
        if denied_department:
            return {
                "retrieved_chunks": [],
                "access_denied_reason": "DEPARTMENT_SCOPE_DENIED",
                "denied_department": denied_department,
            }

    rerank_ms = 0
    # 4. Rerank
    if settings.use_reranker and chunks:
        t_rerank = time.perf_counter()
        chunks = await _arerank(query, chunks)
        rerank_ms = round((time.perf_counter() - t_rerank) * 1000)

    # G9: Early-Exit Grade — bypass rewrite loop nếu đã có đủ chunk chất lượng tốt.
    is_ocr_category = any(c.get("category", "") in ("fixed_assets_management", "invoices_and_tax") for c in chunks)
    early_exit_min_chunks = 2 if is_ocr_category else 3
    early_exit_distance_cap = 0.37 if is_ocr_category else 0.30
    early_exit_score_floor = 0.30 if is_ocr_category else 0.70
    high_quality_chunks = [
        c
        for c in chunks
        if (c.get("distance") is not None and c["distance"] <= early_exit_distance_cap)
        or (c.get("score") is not None and c["score"] >= early_exit_score_floor)
    ]
    should_early_exit = len(high_quality_chunks) >= early_exit_min_chunks

    total_retrieval_ms = round((time.perf_counter() - t_start) * 1000)
    top_sources = list({c.get('source_file') for c in chunks[:5] if c.get('source_file')})
    print(f"[TIMING] [retrieve:accounting] {total_retrieval_ms}ms (embed: {embed_ms}ms, search: {search_ms}ms, rerank: {rerank_ms}ms) | chunks={len(chunks)} | sources={top_sources}")
    print(
        f"[AUDIT-RETRIEVAL] req_id={state.get('request_id', '')} "
        f"tenant={state.get('tenant_id', '')} "
        f"user={state.get('user_id', '')} "
        f"role={user_context.role} "
        f"dept={user_context.department} "
        f"collection={collection_name} "
        f"count={len(chunks)} "
        f"doc_ids={top_sources}"
    )

    return {
        "retrieved_chunks": chunks,
        "rewrite_count": 999 if should_early_exit else state.get("rewrite_count", 0),
    }
