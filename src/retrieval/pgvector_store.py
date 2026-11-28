"""PostgreSQL vector store using the filter and result shapes of the agent."""

import json
from functools import lru_cache
from math import isfinite

from psycopg2.extras import Json, execute_values
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

from src.security.tenant_resolver import validate_tenant_id

_FIELDS = {"documents": "document", "metadatas": "metadata", "embeddings": "embedding::text"}
_COMPARISONS = {"$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<="}


def _predicate(where: dict) -> tuple[str, list]:
    if len(where) != 1:
        raise ValueError("Expected one filter field or logical operator.")
    key, value = next(iter(where.items()))
    if key in {"$and", "$or"}:
        if not isinstance(value, list) or not value:
            raise ValueError("Expected a nonempty filter group.")
        joiner = " AND " if key == "$and" else " OR "
        clauses, params = zip(*(_predicate(child) for child in value), strict=True)
        return "(" + joiner.join(clauses) + ")", [param for group in params for param in group]
    if key.startswith("$"):
        raise ValueError(f"Unsupported vector filter: {key}")
    if not isinstance(value, dict):
        value = {"$eq": value}
    if len(value) != 1:
        raise ValueError("Expected one comparison per filter field.")
    operator, operand = next(iter(value.items()))
    if operator == "$eq":
        if key == "tenant" and isinstance(operand, str):
            return "tenant_id = %s", [operand]
        return "(metadata -> %s) = %s::jsonb", [key, Json(operand)]
    if operator == "$in" and isinstance(operand, list) and operand:
        return "(metadata -> %s) = ANY(%s::jsonb[])", [key, [Json(item) for item in operand]]
    if operator in _COMPARISONS and type(operand) in (int, float) and isfinite(operand):
        sql = f"(jsonb_typeof(metadata -> %s) = 'number' AND (metadata -> %s) {_COMPARISONS[operator]} %s::jsonb)"
        return sql, [key, key, Json(operand)]
    raise ValueError(f"Invalid or unsupported vector comparison: {operator}")


def _where(collection: str, ids: list[str] | None, filters: dict | None) -> tuple[str, list]:
    clauses = ["collection_name = %s"]
    params = [collection]
    if ids is not None:
        clauses.append("chunk_id = ANY(%s::text[])")
        params.append(ids)
    if filters is not None:
        clause, values = _predicate(filters)
        clauses.append(clause)
        params.extend(values)
    return " AND ".join(clauses), params


def _vector(embedding) -> tuple[str, int]:
    values = [float(value) for value in embedding]
    if not values or not any(values) or not all(isfinite(value) for value in values):
        raise ValueError("Expected a finite, nonzero embedding for cosine search.")
    return json.dumps(values, separators=(",", ":")), len(values)


def _result(rows, fields: list[str]) -> dict:
    result = {key: [] for key in ("ids", *fields)}
    for row in rows:
        for key, value in zip(result, row, strict=True):
            result[key].append(json.loads(value) if key == "embeddings" else value)
    return result


def _projection(include: list[str] | None) -> tuple[list[str], str]:
    fields = ["documents", "metadatas"] if include is None else include
    return fields, ", ".join(["chunk_id", *(_FIELDS[field] for field in fields)])


class PgVectorCollection:
    def __init__(self, engine: Engine, name: str):
        self.engine = engine
        self.name = name

    def count(self) -> int:
        with self.engine.connect() as conn:
            return conn.exec_driver_sql(
                "SELECT count(*) FROM knowledge.vector_chunks WHERE collection_name = %s", (self.name,)
            ).scalar_one()

    def get(self, *, ids=None, where=None, include=None, limit=None, offset=0) -> dict:
        fields, projection = _projection(include)
        clause, params = _where(self.name, ids, where)
        query = f"SELECT {projection} FROM knowledge.vector_chunks WHERE {clause} ORDER BY tenant_id, chunk_id LIMIT %s OFFSET %s"
        with self.engine.connect() as conn:
            return _result(conn.exec_driver_sql(query, (*params, limit, offset)), fields)

    def query(self, *, query_embeddings, n_results=10, where=None, include=None) -> dict:
        requested = ["documents", "metadatas", "distances"] if include is None else include
        fields, projection = _projection([field for field in requested if field != "distances"])
        distances = "distances" in requested
        clause, params = _where(self.name, None, where)
        result = {key: [] for key in ("ids", *requested)}
        selection = projection + (", distance" if distances else "")
        sql = f"""
            SELECT {selection} FROM (
                SELECT *, embedding OPERATOR(extensions.<=>) %s::extensions.vector AS distance
                FROM knowledge.vector_chunks WHERE {clause}
                ORDER BY distance, tenant_id, chunk_id LIMIT %s
            ) AS matched ORDER BY distance, tenant_id, chunk_id
        """
        with self.engine.connect() as conn:
            dimensions = conn.exec_driver_sql(
                "SELECT dimensions FROM knowledge.vector_collections WHERE name = %s", (self.name,)
            ).scalar_one_or_none()
            for embedding in query_embeddings:
                vector, width = _vector(embedding)
                if dimensions is not None and width != dimensions:
                    raise ValueError(f"Query dimension {width} does not match {dimensions} for {self.name}.")
                keys = [*fields, "distances"] if distances else fields
                matches = _result(conn.exec_driver_sql(sql, (vector, *params, n_results)), keys)
                for key, values in matches.items():
                    result[key].append(values)
        return result

    def upsert(self, *, ids, documents, metadatas, embeddings) -> None:
        rows = []
        dimensions = set()
        for chunk_id, document, metadata, embedding in zip(ids, documents, metadatas, embeddings, strict=True):
            tenant = validate_tenant_id(metadata.get("tenant", ""))
            if tenant != metadata.get("tenant"):
                raise ValueError("Chunk tenant must match its canonical metadata value.")
            vector, width = _vector(embedding)
            dimensions.add(width)
            rows.append((self.name, tenant, chunk_id, document, Json(metadata), vector))
        if not rows:
            return
        if len(dimensions) != 1:
            raise ValueError("All embeddings in a collection must have the same dimension.")
        width = dimensions.pop()
        with self.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO knowledge.vector_collections(name, dimensions) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (self.name, width),
            )
            expected = conn.exec_driver_sql(
                "SELECT dimensions FROM knowledge.vector_collections WHERE name = %s", (self.name,)
            ).scalar_one()
            if width != expected:
                raise ValueError(f"Embedding dimension {width} does not match {expected} for {self.name}.")
            with conn.connection.cursor() as cursor:
                execute_values(cursor, """
                    INSERT INTO knowledge.vector_chunks (collection_name, tenant_id, chunk_id, document, metadata, embedding)
                    VALUES %s
                    ON CONFLICT (collection_name, tenant_id, chunk_id) DO UPDATE SET
                        document = EXCLUDED.document, metadata = EXCLUDED.metadata, embedding = EXCLUDED.embedding
                """, rows, template="(%s,%s,%s,%s,%s::jsonb,%s::extensions.vector)")

    def delete(self, *, ids=None, where=None) -> None:
        if ids is None and where is None:
            raise ValueError("Deletion requires an explicit chunk or metadata filter.")
        clause, params = _where(self.name, ids, where)
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"DELETE FROM knowledge.vector_chunks WHERE {clause}", tuple(params))


class PgVectorClient:
    def __init__(self, engine: Engine):
        self.engine = engine

    def get_collection(self, name: str) -> PgVectorCollection:
        return PgVectorCollection(self.engine, name)

    def list_collections(self) -> list[str]:
        with self.engine.connect() as conn:
            return list(conn.exec_driver_sql("SELECT name FROM knowledge.vector_collections ORDER BY name").scalars())


@lru_cache
def pgvector_client(dsn: str) -> PgVectorClient:
    if not dsn:
        raise ValueError("VECTOR_DATABASE_URL or DATABASE_URL is required for pgvector.")
    url = make_url(dsn)
    if url.get_backend_name() not in {"postgres", "postgresql"}:
        raise ValueError("The pgvector backend requires a PostgreSQL connection URL.")
    engine = create_engine(url.set(drivername="postgresql+psycopg2"), pool_pre_ping=True,
                           connect_args={"connect_timeout": 8})
    return PgVectorClient(engine)
