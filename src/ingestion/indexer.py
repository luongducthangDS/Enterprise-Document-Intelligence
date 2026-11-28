from threading import Lock

import chromadb
from chromadb.api.models.Collection import Collection

from src.config import Settings
from src.ingestion.metadata import Chunk
from src.retrieval.pgvector_store import PgVectorClient, PgVectorCollection, pgvector_client
from src.security.tenant_resolver import get_tenant_collection_name, validate_tenant_id

_LOCAL_CHROMA_INIT_LOCK = Lock()


def collection_name_for_department(
    department: str | None,
    settings: Settings,
    tenant_id: str | None = None,
) -> str:
    """Map a department to a tenant-isolated collection without moving the active baseline."""
    tenant = validate_tenant_id(tenant_id or settings.active_tenant)
    active_tenant = validate_tenant_id(settings.active_tenant)
    normalized = (department or "").strip().upper().replace("&", "AND")

    if normalized in {"ACCOUNTING", "FINANCE", "FINANCE_ACCOUNTING"}:
        if tenant == active_tenant:
            return settings.chroma_accounting_collection_name
        return f"tenant_{tenant}_accounting_documents"
    if normalized in {"PRODUCT", "PRODUCT_MANAGEMENT"}:
        if tenant == active_tenant:
            return settings.chroma_product_collection_name
        return f"tenant_{tenant}_product_documents"
    # SSOT: department "mặc định" (HR/IT/...) resolve về đúng collection mà
    # retrieval đọc (tenant resolver) — không dùng settings.chroma_collection_name
    # vì env đó drift được (đã gây BUG-02: ghi hr_documents, đọc tenant_*_knowledge).
    return get_tenant_collection_name(tenant)


def collection_name_for_chunks(chunks: list[Chunk], settings: Settings) -> str:
    if not chunks:
        raise ValueError("Không thể chọn collection cho danh sách chunk rỗng")
    tenant = str(chunks[0].metadata.tenant or "").strip()
    if not tenant:
        raise ValueError("Chunk write/rebuild bắt buộc có tenant")
    return collection_name_for_department(chunks[0].metadata.department, settings, tenant)


def get_chroma_client(settings: Settings) -> chromadb.ClientAPI:
    """"cloud" (Chroma Cloud, dùng chung team + server) hoặc "local"
    (PersistentClient trên đĩa — chỉ dùng dev/test offline, KHÔNG sống được trên
    Render vì free/standard tier không có persistent disk)."""
    if settings.vector_db_backend == "cloud":
        return chromadb.CloudClient(
            tenant=settings.chroma_cloud_tenant,
            database=settings.chroma_cloud_database,
            api_key=settings.chroma_cloud_api_key,
        )
    if settings.vector_db_backend != "local":
        raise ValueError("Select a Chroma backend for this Chroma-specific operation.")
    # Parallel first requests can otherwise construct the same native client twice.
    with _LOCAL_CHROMA_INIT_LOCK:
        return chromadb.PersistentClient(path=settings.chroma_persist_dir)


def get_vector_client(settings: Settings) -> chromadb.ClientAPI | PgVectorClient:
    if settings.vector_db_backend == "pgvector":
        return pgvector_client(settings.vector_database_url or settings.database_url)
    return get_chroma_client(settings)


def get_collection(client: chromadb.ClientAPI | PgVectorClient, name: str) -> Collection | PgVectorCollection:
    # Không truyền embedding_function — embedding luôn tính thủ công qua
    # src/ingestion/embeddings.py rồi truyền trực tiếp vào add/upsert/query, để
    # Chroma không phụ thuộc phải hiểu đúng response shape của FPT.AI Marketplace.
    # Mỗi model embedding một bộ collection riêng (vd "_gemini"): vector của hai
    # model khác nhau không so được với nhau. Mọi đọc/ghi lúc chạy đi qua đây.
    from src.config import get_settings

    name = name + get_settings().chroma_collection_suffix
    if isinstance(client, PgVectorClient):
        return client.get_collection(name)
    return client.get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})


def safe_delete_collection(
    client: chromadb.ClientAPI,
    collection_name: str,
    allow_destructive: bool = False,
    environment_override: str | None = None,
) -> None:
    """Guardrail P0-A: Chặn việc xóa collection trừ khi có cờ admin tường minh
    và TUYỆT ĐỐI không được phép xóa trên môi trường PRODUCTION."""
    from src.config import get_settings
    settings = get_settings()
    env = environment_override or settings.app_env

    if env == "production":
        raise PermissionError(
            f"CRITICAL SAFETY GUARDRAIL: delete_collection('{collection_name}') is strictly PROHIBITED "
            "in PRODUCTION environment under any circumstances."
        )

    if not allow_destructive:
        raise PermissionError(
            f"CRITICAL SAFETY GUARDRAIL: Destructive collection deletion blocked for '{collection_name}'. "
            "Normal re-index operations must use selective document purging. "
            "If an administrative reset is genuinely required, pass explicit authorization."
        )

    client.delete_collection(collection_name)

def delete_by_source_stem(collection: Collection | PgVectorCollection, source_stem: str, tenant_id: str) -> None:
    """Delete one document only inside an explicitly authenticated tenant."""
    tenant = validate_tenant_id(tenant_id)
    collection.delete(where={"$and": [{"source_stem": source_stem}, {"tenant": tenant}]})


def disable_retrieval_by_source_stem(collection: Collection | PgVectorCollection, source_stem: str, tenant_id: str) -> int:
    """Lưu trữ chunk cũ bằng cách đánh dấu retrieval_enabled=False thay vì xóa.
    Giúp AI không dùng chunk cũ khi trả lời nhưng vẫn giữ lại lịch sử vector.
    Trả về số chunk đã được disable."""
    tenant = validate_tenant_id(tenant_id)
    existing = collection.get(
        where={"$and": [{"source_stem": source_stem}, {"tenant": tenant}]},
        include=["metadatas", "embeddings", "documents"],
    )
    if not existing or not existing.get("ids"):
        return 0

    ids = existing["ids"]
    metadatas = existing["metadatas"]
    embeddings = existing.get("embeddings") or []
    documents = existing.get("documents") or []

    updated_metadatas = []
    for m in metadatas:
        m_updated = dict(m)
        m_updated["retrieval_enabled"] = False
        m_updated["publication_status"] = "archived"
        m_updated["artifact_state"] = "superseded"
        updated_metadatas.append(m_updated)

    upsert_kwargs: dict = {
        "ids": ids,
        "metadatas": updated_metadatas,
        "documents": documents if documents else [""] * len(ids),
    }
    if embeddings:
        upsert_kwargs["embeddings"] = embeddings

    collection.upsert(**upsert_kwargs)
    return len(ids)


def upsert_chunks(collection: Collection | PgVectorCollection, chunks: list[Chunk], embeddings: list[list[float]]) -> None:
    if len(chunks) != len(embeddings):
        raise ValueError(f"chunks ({len(chunks)}) và embeddings ({len(embeddings)}) không khớp số lượng")
    collection.upsert(
        ids=[c.metadata.chunk_id for c in chunks],
        embeddings=embeddings,
        documents=[c.text for c in chunks],
        metadatas=[c.metadata.to_chroma_metadata() for c in chunks],
    )

