begin;

create schema if not exists extensions;
create extension if not exists vector with schema extensions;

create table if not exists knowledge.vector_collections (
    name text primary key,
    dimensions integer not null check (dimensions between 1 and 16000),
    unique (name, dimensions)
);

create table if not exists knowledge.vector_chunks (
    collection_name text not null,
    tenant_id text not null check (tenant_id ~ '^[a-z0-9_-]{1,64}$'),
    chunk_id text not null,
    document text not null,
    metadata jsonb not null check (metadata -> 'tenant' is not distinct from to_jsonb(tenant_id)),
    embedding extensions.vector not null,
    dimensions integer generated always as (extensions.vector_dims(embedding)) stored,
    primary key (collection_name, tenant_id, chunk_id),
    foreign key (collection_name, dimensions) references knowledge.vector_collections(name, dimensions)
        on delete cascade
);

revoke all on knowledge.vector_collections, knowledge.vector_chunks from public;

do $$
begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        revoke all on knowledge.vector_collections, knowledge.vector_chunks from anon;
    end if;
    if exists (select 1 from pg_roles where rolname = 'authenticated') then
        revoke all on knowledge.vector_collections, knowledge.vector_chunks from authenticated;
    end if;
    if exists (select 1 from pg_roles where rolname = 'app_backend') then
        grant usage on schema knowledge, extensions to app_backend;
        grant select, insert, update on knowledge.vector_collections to app_backend;
        grant select, insert, update, delete on knowledge.vector_chunks to app_backend;
    end if;
end;
$$;

commit;
